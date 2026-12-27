"""Cliente Google Drive API v3 com OAuth 2.0 e upload resumível verificado por MD5.

Baseado no padrão utilizado em pessoal_backup-disco-servidor (google-auth,
google-auth-oauthlib e requests).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote

from shared.env import EnvError, get_env_value

logger = logging.getLogger("reencoding_animes.gdrive")

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}

DEFAULT_ROOT_FOLDER_NAME = "Animes"
DEFAULT_SUBFOLDER_NAME = "original"
DEFAULT_REENCODED_SUBFOLDER_NAME = "reencodados"
DEFAULT_UPLOAD_CHUNK_MB = 8
DEFAULT_MAX_RETRIES = 6


class DriveUploadError(RuntimeError):
    """Falha persistente na comunicação ou upload para o Google Drive."""


class UploadIntegrityError(DriveUploadError):
    """Checksum MD5 ou tamanho retornado pelo Google Drive diverge do arquivo local."""


@dataclass(frozen=True)
class DriveConfig:
    google_client_id: str
    google_client_secret: str
    token_path: Path
    root_folder_name: str = DEFAULT_ROOT_FOLDER_NAME
    subfolder_name: str = DEFAULT_SUBFOLDER_NAME
    upload_chunk_mb: int = DEFAULT_UPLOAD_CHUNK_MB
    max_retries: int = DEFAULT_MAX_RETRIES
    reencoded_subfolder_name: str = DEFAULT_REENCODED_SUBFOLDER_NAME

    @property
    def upload_chunk_bytes(self) -> int:
        # API do Google Drive exige chunks múltiplos de 256 KiB; 1 MiB+ atende com folga.
        return max(1, self.upload_chunk_mb) * 1024 * 1024

    def validate_credentials(self) -> None:
        if not self.google_client_id or not self.google_client_secret:
            raise EnvError(
                "GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET devem estar definidos no .env "
                "ou nas variáveis de ambiente (veja .env.example)."
            )


@dataclass(frozen=True)
class DriveQuota:
    user_email: str
    limit_bytes: int | None
    usage_bytes: int
    free_bytes: int | None


@dataclass(frozen=True)
class DriveUploadResult:
    file_id: str
    name: str
    size_bytes: int
    md5_checksum: str
    local_md5: str
    local_size_bytes: int
    ja_existia: bool = False


def load_drive_config(env_file: Path | None, state_dir: Path) -> DriveConfig:
    """Carrega configurações do Google Drive a partir do ambiente e/ou arquivo .env."""
    client_id = get_env_value("GOOGLE_CLIENT_ID", env_file=env_file) or ""
    client_secret = get_env_value("GOOGLE_CLIENT_SECRET", env_file=env_file) or ""
    root_folder = get_env_value("GDRIVE_ROOT_FOLDER_NAME", env_file=env_file) or DEFAULT_ROOT_FOLDER_NAME
    subfolder = get_env_value("GDRIVE_SUBFOLDER_NAME", env_file=env_file) or DEFAULT_SUBFOLDER_NAME
    reencoded_subfolder = (
        get_env_value("GDRIVE_REENCODED_SUBFOLDER_NAME", env_file=env_file)
        or DEFAULT_REENCODED_SUBFOLDER_NAME
    )

    raw_chunk = get_env_value("UPLOAD_CHUNK_MB", env_file=env_file)
    try:
        upload_chunk_mb = int(raw_chunk) if raw_chunk else DEFAULT_UPLOAD_CHUNK_MB
        if upload_chunk_mb < 1:
            raise ValueError
    except ValueError as exc:
        raise EnvError(f"UPLOAD_CHUNK_MB inválido: '{raw_chunk}'. Use um inteiro >= 1.") from exc

    raw_retries = get_env_value("MAX_RETRIES", env_file=env_file)
    try:
        max_retries = int(raw_retries) if raw_retries else DEFAULT_MAX_RETRIES
        if max_retries < 1:
            raise ValueError
    except ValueError as exc:
        raise EnvError(f"MAX_RETRIES inválido: '{raw_retries}'. Use um inteiro >= 1.") from exc

    return DriveConfig(
        google_client_id=client_id,
        google_client_secret=client_secret,
        token_path=state_dir / "token.json",
        root_folder_name=root_folder.strip(),
        subfolder_name=subfolder.strip(),
        upload_chunk_mb=upload_chunk_mb,
        max_retries=max_retries,
        reencoded_subfolder_name=reencoded_subfolder.strip(),
    )


def _import_google_deps():
    try:
        import requests
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError(
            "Dependências do Google Drive não instaladas. "
            "Crie/ative um ambiente virtual e execute: pip install -r requirements.txt"
        ) from exc
    return requests, Request, Credentials, InstalledAppFlow


def _oauth_client_config(config: DriveConfig) -> dict[str, object]:
    return {
        "installed": {
            "client_id": config.google_client_id,
            "client_secret": config.google_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "redirect_uris": ["http://localhost"],
        }
    }


def _save_token(token_path: Path, creds_json: str) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_suffix(".json.tmp")
    tmp.write_text(creds_json, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, token_path)
    os.chmod(token_path, 0o600)


def run_interactive_auth(config: DriveConfig, open_browser: bool = True) -> Path:
    """Executa o fluxo OAuth 2.0 uma única vez e grava state/token.json."""
    config.validate_credentials()
    _, _, _, InstalledAppFlow = _import_google_deps()

    flow = InstalledAppFlow.from_client_config(_oauth_client_config(config), DRIVE_SCOPES)
    creds = flow.run_local_server(
        port=0,
        open_browser=open_browser,
        authorization_prompt_message=(
            "\nAbra a URL abaixo no navegador para autorizar o acesso ao Google Drive:\n{url}\n"
        ),
        success_message="Autorização concluída! Pode fechar esta aba e voltar ao terminal.",
        access_type="offline",
        prompt="consent",
    )
    _save_token(config.token_path, creds.to_json())
    logger.info("Token OAuth salvo com sucesso em %s", config.token_path)
    return config.token_path


def parse_range_header(range_header: str | None) -> int:
    """Extrai o próximo offset a enviar a partir do cabeçalho Range: bytes=0-<end>."""
    if not range_header:
        return 0
    range_part = range_header.split("=", 1)[1].strip() if "=" in range_header else range_header.strip()
    if "-" not in range_part:
        return 0
    _, end_str = range_part.split("-", 1)
    try:
        return int(end_str) + 1
    except ValueError:
        return 0


def compute_file_md5(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    """Calcula o MD5 hexadecimal de um arquivo local."""
    md5 = hashlib.md5()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            md5.update(buf)
    return md5.hexdigest()


class GoogleDriveClient:
    """Cliente de alto nível para pastas e upload resumível no Google Drive v3."""

    def __init__(
        self,
        config: DriveConfig,
        *,
        session: Any = None,
        creds: Any = None,
        request_adapter: Any = None,
        request_exception_type: type[Exception] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn

        if session is not None and creds is not None:
            self._session = session
            self._creds = creds
            self._Request = request_adapter or (lambda: None)
            self._request_exc: type[Exception] = request_exception_type or OSError
        else:
            requests, Request, Credentials, _ = _import_google_deps()
            self._session = requests.Session()
            self._Request = Request
            self._Credentials = Credentials
            self._request_exc = requests.RequestException
            self._creds = self._load_credentials()

    def _load_credentials(self):
        if not self.config.token_path.is_file():
            raise FileNotFoundError(
                f"Token OAuth não encontrado em '{self.config.token_path}'. "
                "Execute primeiro: python3 02_upload_google_drive/main.py auth"
            )
        creds = self._Credentials.from_authorized_user_file(
            str(self.config.token_path), DRIVE_SCOPES
        )
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                logger.info("Renovando access token OAuth expirado...")
                creds.refresh(self._Request())
                _save_token(self.config.token_path, creds.to_json())
            else:
                raise RuntimeError(
                    "Token OAuth inválido ou sem refresh_token. "
                    "Execute novamente: python3 02_upload_google_drive/main.py auth"
                )
        return creds

    def _refresh_token(self) -> None:
        self._creds.refresh(self._Request())
        _save_token(self.config.token_path, self._creds.to_json())

    def _ensure_valid_token(self) -> str:
        if not self._creds.valid:
            self._refresh_token()
        return str(self._creds.token)

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._ensure_valid_token()}"}
        if extra:
            headers.update(extra)
        return headers

    def _sleep_backoff(self, attempt: int) -> None:
        base = min(60.0, float(2**attempt))
        jitter = random.uniform(0.0, base * 0.25)
        delay = base + jitter
        logger.warning(
            "Aguardando %.1fs antes da próxima tentativa (%d/%d)...",
            delay,
            attempt + 1,
            self.config.max_retries,
        )
        self._sleep(delay)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
        timeout: int = 60,
    ) -> dict[str, object]:
        last_exc: Exception | None = None
        for attempt in range(self.config.max_retries):
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._auth_headers(),
                    timeout=timeout,
                )
                if resp.status_code == 401:
                    self._refresh_token()
                    continue
                if resp.status_code in TRANSIENT_HTTP_CODES:
                    logger.warning(
                        "Resposta HTTP %d em %s %s: %s",
                        resp.status_code,
                        method,
                        url,
                        resp.text[:300],
                    )
                    self._sleep_backoff(attempt)
                    continue
                if resp.status_code >= 400:
                    raise DriveUploadError(
                        f"Erro Google Drive API HTTP {resp.status_code}: {resp.text[:500]}"
                    )
                return resp.json() if resp.content else {}
            except self._request_exc as exc:
                last_exc = exc
                logger.warning("Erro de rede em %s %s: %s", method, url, exc)
                self._sleep_backoff(attempt)
        raise DriveUploadError(
            f"Falha persistente após {self.config.max_retries} tentativas em {method} {url}: {last_exc}"
        )

    # --- Quota & pastas ---
    def get_quota(self) -> DriveQuota:
        data = self._request_json(
            "GET",
            f"{DRIVE_API_BASE}/about",
            params={"fields": "user(emailAddress),storageQuota(limit,usage,usageInDrive)"},
        )
        user = data.get("user") or {}
        quota = data.get("storageQuota") or {}
        email = str(user.get("emailAddress", "desconhecido"))
        limit = int(quota["limit"]) if quota.get("limit") is not None else None
        usage = int(quota.get("usage", 0))
        free = (limit - usage) if limit is not None else None
        return DriveQuota(user_email=email, limit_bytes=limit, usage_bytes=usage, free_bytes=free)

    @staticmethod
    def _escape_q(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def find_item_in_folder(
        self,
        name: str,
        parent_id: str | None,
        mime_type: str | None = None,
    ) -> dict[str, object] | None:
        clauses = [f"name = '{self._escape_q(name)}'", "trashed = false"]
        if parent_id:
            clauses.append(f"'{self._escape_q(parent_id)}' in parents")
        else:
            clauses.append("'root' in parents")
        if mime_type:
            clauses.append(f"mimeType = '{self._escape_q(mime_type)}'")

        data = self._request_json(
            "GET",
            f"{DRIVE_API_BASE}/files",
            params={
                "q": " and ".join(clauses),
                "fields": "files(id,name,mimeType,size,md5Checksum)",
                "pageSize": "5",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        files = data.get("files") or []
        return files[0] if files else None

    def ensure_folder(self, name: str, parent_id: str | None = None) -> str:
        """Retorna o ID da pasta se já existir no pai informado, ou cria uma nova."""
        existing = self.find_item_in_folder(name, parent_id, mime_type=FOLDER_MIME)
        if existing is not None:
            return str(existing["id"])

        body: dict[str, object] = {"name": name, "mimeType": FOLDER_MIME}
        if parent_id:
            body["parents"] = [parent_id]

        created = self._request_json(
            "POST",
            f"{DRIVE_API_BASE}/files",
            params={"fields": "id,name", "supportsAllDrives": "true"},
            json_body=body,
        )
        folder_id = str(created["id"])
        logger.info("Pasta criada no Google Drive: %s (id=%s)", name, folder_id)
        return folder_id

    def ensure_animes_original_folder(self) -> tuple[str, str]:
        """Garante <root_folder_name>/<subfolder_name> na raiz do Google Drive (Animes/original)."""
        root_id = self.ensure_folder(self.config.root_folder_name, parent_id=None)
        sub_id = self.ensure_folder(self.config.subfolder_name, parent_id=root_id)
        return root_id, sub_id

    def list_items_in_folder(
        self,
        parent_id: str,
        mime_type: str | None = None,
    ) -> list[dict[str, object]]:
        """Lista todos os itens (não removidos) dentro de uma pasta do Google Drive."""
        clauses = ["trashed = false", f"'{self._escape_q(parent_id)}' in parents"]
        if mime_type:
            clauses.append(f"mimeType = '{self._escape_q(mime_type)}'")
        query = " and ".join(clauses)

        items: list[dict[str, object]] = []
        page_token: str | None = None
        while True:
            params: dict[str, str] = {
                "q": query,
                "fields": "nextPageToken,files(id,name,mimeType,size,md5Checksum,modifiedTime)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            data = self._request_json("GET", f"{DRIVE_API_BASE}/files", params=params)
            batch = data.get("files") or []
            if isinstance(batch, list):
                items.extend(batch)
            next_token = data.get("nextPageToken")
            if not next_token:
                break
            page_token = str(next_token)
        return items

    def find_folder_path(self, folder_names: list[str]) -> str | None:
        """Resolve um caminho de pastas a partir da raiz ('root') sem criar pastas."""
        parent_id: str | None = None
        for name in folder_names:
            clean = name.strip()
            if not clean:
                continue
            found = self.find_item_in_folder(clean, parent_id, mime_type=FOLDER_MIME)
            if found is None:
                return None
            parent_id = str(found["id"])
        return parent_id

    def download_bytes(self, file_id: str, *, timeout: int = 60) -> bytes:
        """Baixa um arquivo pequeno (ex.: .meta.json) inteiro para memória."""
        url = f"{DRIVE_API_BASE}/files/{quote(file_id)}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        last_exc: Exception | None = None

        for attempt in range(self.config.max_retries):
            try:
                resp = self._session.request(
                    "GET",
                    url,
                    params=params,
                    headers=self._auth_headers(),
                    timeout=timeout,
                )
                if resp.status_code == 401:
                    self._refresh_token()
                    continue
                if resp.status_code in TRANSIENT_HTTP_CODES:
                    logger.warning(
                        "Resposta HTTP %d ao baixar '%s': %s",
                        resp.status_code,
                        file_id,
                        resp.text[:300],
                    )
                    self._sleep_backoff(attempt)
                    continue
                if resp.status_code >= 400:
                    raise DriveUploadError(
                        f"Erro Google Drive API HTTP {resp.status_code} ao baixar '{file_id}': "
                        f"{resp.text[:500]}"
                    )
                return bytes(resp.content)
            except self._request_exc as exc:
                last_exc = exc
                logger.warning("Erro de rede ao baixar '%s': %s", file_id, exc)
                self._sleep_backoff(attempt)

        raise DriveUploadError(
            f"Falha persistente após {self.config.max_retries} tentativas ao baixar '{file_id}': {last_exc}"
        )

    def iter_download_chunks(
        self,
        file_id: str,
        *,
        total_size: int | None = None,
        chunk_size: int = 256 * 1024,
        stop_event: Any = None,
        timeout: tuple[int, int] = (30, 120),
    ) -> Iterator[bytes]:
        """Faz streaming de um arquivo do Google Drive com retomada automática via HTTP Range."""
        url = f"{DRIVE_API_BASE}/files/{quote(file_id)}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        offset = 0
        consecutive_failures = 0

        while True:
            if stop_event is not None and stop_event.is_set():
                return
            if total_size is not None and offset >= total_size:
                return

            extra_headers = {"Range": f"bytes={offset}-"} if offset > 0 else None
            resp = None
            try:
                resp = self._session.request(
                    "GET",
                    url,
                    params=params,
                    headers=self._auth_headers(extra_headers),
                    stream=True,
                    timeout=timeout,
                )

                if resp.status_code == 401:
                    resp.close()
                    self._refresh_token()
                    continue

                if resp.status_code == 416 and offset > 0:
                    resp.close()
                    return

                if resp.status_code in TRANSIENT_HTTP_CODES:
                    snippet = resp.text[:300]
                    resp.close()
                    consecutive_failures += 1
                    logger.warning(
                        "HTTP %d temporário no download de '%s' (offset=%d): %s",
                        resp.status_code,
                        file_id,
                        offset,
                        snippet,
                    )
                    if consecutive_failures >= self.config.max_retries:
                        raise DriveUploadError(
                            f"Erro persistente HTTP {resp.status_code} ao baixar '{file_id}': {snippet}"
                        )
                    self._sleep_backoff(consecutive_failures - 1)
                    continue

                if resp.status_code >= 400:
                    snippet = resp.text[:500]
                    resp.close()
                    raise DriveUploadError(
                        f"Erro definitivo HTTP {resp.status_code} ao baixar '{file_id}': {snippet}"
                    )

                to_skip = offset if (offset > 0 and resp.status_code == 200) else 0
                try:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if stop_event is not None and stop_event.is_set():
                            return
                        if not chunk:
                            continue
                        if to_skip > 0:
                            if len(chunk) <= to_skip:
                                to_skip -= len(chunk)
                                continue
                            chunk = chunk[to_skip:]
                            to_skip = 0
                        offset += len(chunk)
                        consecutive_failures = 0
                        yield chunk
                finally:
                    resp.close()

                if stop_event is not None and stop_event.is_set():
                    return
                if total_size is None or offset >= total_size:
                    return

                # Conexão encerrou antes do tamanho esperado: retoma do byte exato.
                consecutive_failures += 1
                logger.warning(
                    "Conexão encerrada prematuramente em '%s' (%d / %d bytes); retomando...",
                    file_id,
                    offset,
                    total_size,
                )
                if consecutive_failures >= self.config.max_retries:
                    raise DriveUploadError(
                        f"Download incompleto de '{file_id}': {offset} de {total_size} bytes."
                    )
                self._sleep_backoff(consecutive_failures - 1)

            except self._request_exc as exc:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if stop_event is not None and stop_event.is_set():
                    return
                consecutive_failures += 1
                logger.warning(
                    "Erro de rede durante download de '%s' (offset=%d): %s",
                    file_id,
                    offset,
                    exc,
                )
                if consecutive_failures >= self.config.max_retries:
                    raise DriveUploadError(
                        f"Falha persistente de rede ao baixar '{file_id}': {exc}"
                    ) from exc
                self._sleep_backoff(consecutive_failures - 1)

    def verify_file_intact(
        self,
        file_id: str,
        *,
        expected_size: int | None = None,
        expected_md5: str | None = None,
    ) -> tuple[bool, str]:
        """Reconfirma na API do Google Drive que o arquivo existe, não está na lixeira e bate tamanho/MD5."""
        url = f"{DRIVE_API_BASE}/files/{quote(file_id)}"
        try:
            data = self._request_json(
                "GET",
                url,
                params={
                    "fields": "id,name,trashed,size,md5Checksum",
                    "supportsAllDrives": "true",
                },
            )
        except DriveUploadError as exc:
            return False, f"Arquivo não encontrado ou inacessível no Drive (id={file_id}): {exc}"

        if data.get("trashed") is True:
            return False, f"Arquivo (id={file_id}) está na lixeira do Google Drive!"

        drive_size = int(data.get("size", -1)) if data.get("size") is not None else -1
        drive_md5 = str(data.get("md5Checksum", "")).lower()

        if expected_size is not None and expected_size > 0 and drive_size != expected_size:
            return (
                False,
                f"Tamanho diverge no Drive (id={file_id}): esperado={expected_size}, drive={drive_size}.",
            )
        if expected_md5 and drive_md5 != expected_md5.lower():
            return (
                False,
                f"MD5 diverge no Drive (id={file_id}): esperado={expected_md5.lower()}, drive={drive_md5}.",
            )
        return True, "Confirmado íntegro no Google Drive."

    # --- Upload resumível ---
    def _initiate_resumable_session(
        self,
        remote_name: str,
        parent_id: str,
        mime_type: str = "application/octet-stream",
        total_size: int | None = None,
        existing_file_id: str | None = None,
    ) -> str:
        if existing_file_id:
            method = "PATCH"
            url = (
                f"{DRIVE_UPLOAD_BASE}/files/{quote(existing_file_id)}"
                "?uploadType=resumable&fields=id,name,size,md5Checksum&supportsAllDrives=true"
            )
            metadata: dict[str, object] = {"name": remote_name}
        else:
            method = "POST"
            url = (
                f"{DRIVE_UPLOAD_BASE}/files"
                "?uploadType=resumable&fields=id,name,size,md5Checksum&supportsAllDrives=true"
            )
            metadata = {"name": remote_name, "parents": [parent_id]}

        extra_headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
        }
        if total_size is not None:
            extra_headers["X-Upload-Content-Length"] = str(total_size)

        last_exc: Exception | None = None
        for attempt in range(self.config.max_retries):
            try:
                resp = self._session.request(
                    method,
                    url,
                    headers=self._auth_headers(extra_headers),
                    data=json.dumps(metadata).encode("utf-8"),
                    timeout=60,
                )
                if resp.status_code == 401:
                    self._refresh_token()
                    continue
                if resp.status_code in TRANSIENT_HTTP_CODES:
                    logger.warning(
                        "Erro HTTP %d ao iniciar sessão resumível: %s",
                        resp.status_code,
                        resp.text[:300],
                    )
                    self._sleep_backoff(attempt)
                    continue
                if resp.status_code >= 400:
                    raise DriveUploadError(
                        f"Erro ao iniciar sessão de upload HTTP {resp.status_code}: {resp.text[:500]}"
                    )
                location = resp.headers.get("Location")
                if not location:
                    raise DriveUploadError(
                        "Google Drive não retornou cabeçalho Location na sessão resumível."
                    )
                return str(location)
            except self._request_exc as exc:
                last_exc = exc
                logger.warning("Erro de rede ao iniciar sessão resumível: %s", exc)
                self._sleep_backoff(attempt)
        raise DriveUploadError(f"Não foi possível iniciar sessão de upload após retries: {last_exc}")

    def _query_session_offset(
        self,
        session_uri: str,
        total_size: int | None,
    ) -> tuple[str, int | dict[str, object]]:
        total_str = str(total_size) if total_size is not None else "*"
        headers = self._auth_headers(
            {"Content-Length": "0", "Content-Range": f"bytes */{total_str}"}
        )
        try:
            resp = self._session.put(session_uri, headers=headers, timeout=60)
        except self._request_exc as exc:
            logger.warning("Erro ao consultar offset da sessão resumível: %s", exc)
            return "error", 0

        if resp.status_code in (200, 201):
            return "done", resp.json()
        if resp.status_code == 308:
            return "resume", parse_range_header(resp.headers.get("Range"))
        if resp.status_code in (404, 410):
            return "expired", 0
        if resp.status_code == 401:
            self._refresh_token()
            return "error", 0
        return "error", 0

    def _verify_upload_response(
        self,
        data: dict[str, object],
        expected_md5: str,
        expected_size: int,
        remote_name: str,
    ) -> DriveUploadResult:
        file_id = str(data["id"])
        drive_md5 = str(data.get("md5Checksum", "")).lower()
        drive_size = int(data.get("size", -1))

        if drive_size != expected_size or (drive_md5 and drive_md5 != expected_md5.lower()):
            raise UploadIntegrityError(
                f"Divergência de integridade em {remote_name} (drive_id={file_id}): "
                f"local=(size={expected_size}, md5={expected_md5}) vs "
                f"drive=(size={drive_size}, md5={drive_md5}). Arquivo local mantido."
            )
        if not drive_md5:
            raise UploadIntegrityError(
                f"Google Drive não retornou md5Checksum para {remote_name} (drive_id={file_id}). "
                "Arquivo local mantido por segurança."
            )
        return DriveUploadResult(
            file_id=file_id,
            name=str(data.get("name", remote_name)),
            size_bytes=drive_size,
            md5_checksum=drive_md5,
            local_md5=expected_md5.lower(),
            local_size_bytes=expected_size,
            ja_existia=False,
        )

    def upload_file_resumable(
        self,
        local_path: Path,
        remote_name: str,
        parent_id: str,
        expected_md5: str,
        *,
        resumable_uri: str | None = None,
        on_session_uri: Callable[[str], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        mime_type: str = "application/octet-stream",
        overwrite_if_different: bool = False,
    ) -> DriveUploadResult:
        """Envia arquivo local por upload resumível com retry de byte exato e validação de MD5."""
        total_size = local_path.stat().st_size

        existing = self.find_item_in_folder(remote_name, parent_id)
        existing_file_id: str | None = None
        if existing is not None:
            ex_md5 = str(existing.get("md5Checksum", "")).lower()
            ex_size = int(existing.get("size", -1))
            if ex_md5 == expected_md5.lower() and ex_size == total_size:
                logger.info(
                    "Arquivo '%s' já existe íntegro no Google Drive (id=%s, md5=%s). Pulando reenvio.",
                    remote_name,
                    existing["id"],
                    ex_md5,
                )
                return DriveUploadResult(
                    file_id=str(existing["id"]),
                    name=str(existing["name"]),
                    size_bytes=ex_size,
                    md5_checksum=ex_md5,
                    local_md5=expected_md5.lower(),
                    local_size_bytes=total_size,
                    ja_existia=True,
                )
            if overwrite_if_different:
                existing_file_id = str(existing["id"])

        session_uri = resumable_uri
        offset = 0

        if session_uri:
            status, info = self._query_session_offset(session_uri, total_size)
            if status == "done" and isinstance(info, dict):
                return self._verify_upload_response(info, expected_md5, total_size, remote_name)
            if status == "resume" and isinstance(info, int):
                offset = info
                logger.info(
                    "Retomando sessão de upload de '%s' a partir de %.2f MB / %.2f MB...",
                    remote_name,
                    offset / (1024**2),
                    total_size / (1024**2),
                )
            else:
                logger.info("Sessão anterior de '%s' expirou; iniciando nova sessão...", remote_name)
                session_uri = None

        if not session_uri:
            session_uri = self._initiate_resumable_session(
                remote_name=remote_name,
                parent_id=parent_id,
                mime_type=mime_type,
                total_size=total_size,
                existing_file_id=existing_file_id,
            )
            if on_session_uri is not None:
                on_session_uri(session_uri)

        chunk_size = self.config.upload_chunk_bytes
        consecutive_failures = 0

        with open(local_path, "rb") as fh:
            while offset < total_size or total_size == 0:
                fh.seek(offset)
                chunk = fh.read(chunk_size) if total_size > 0 else b""
                end_byte = offset + len(chunk) - 1

                if total_size == 0:
                    headers = self._auth_headers(
                        {"Content-Length": "0", "Content-Type": mime_type}
                    )
                else:
                    headers = self._auth_headers(
                        {
                            "Content-Length": str(len(chunk)),
                            "Content-Type": mime_type,
                            "Content-Range": f"bytes {offset}-{end_byte}/{total_size}",
                        }
                    )

                try:
                    resp = self._session.put(
                        session_uri,
                        headers=headers,
                        data=chunk,
                        timeout=(300, 300),
                    )
                except self._request_exc as exc:
                    st, info = self._query_session_offset(session_uri, total_size)
                    if st == "done" and isinstance(info, dict):
                        if on_progress is not None:
                            on_progress(total_size, total_size)
                        return self._verify_upload_response(
                            info, expected_md5, total_size, remote_name
                        )
                    if st == "resume" and isinstance(info, int) and info > offset:
                        logger.warning(
                            "Timeout/rede enviando '%s' (avançou %d -> %d bytes; retomando): %s",
                            remote_name,
                            offset,
                            info,
                            exc,
                        )
                        offset = info
                        consecutive_failures = 0
                        if on_progress is not None:
                            on_progress(offset, total_size)
                        continue

                    consecutive_failures += 1
                    logger.warning(
                        "Erro de rede enviando '%s' (offset=%d): %s", remote_name, offset, exc
                    )
                    if consecutive_failures >= self.config.max_retries:
                        raise DriveUploadError(
                            f"Falha persistente de rede ao enviar '{remote_name}': {exc}"
                        ) from exc
                    self._sleep_backoff(consecutive_failures - 1)
                    if st == "resume" and isinstance(info, int):
                        offset = info
                    elif st == "expired":
                        session_uri = self._initiate_resumable_session(
                            remote_name,
                            parent_id,
                            mime_type=mime_type,
                            total_size=total_size,
                            existing_file_id=existing_file_id,
                        )
                        if on_session_uri is not None:
                            on_session_uri(session_uri)
                        offset = 0
                    continue

                if resp.status_code in (200, 201):
                    if on_progress is not None:
                        on_progress(total_size, total_size)
                    return self._verify_upload_response(
                        resp.json(), expected_md5, total_size, remote_name
                    )

                if resp.status_code == 308:
                    consecutive_failures = 0
                    offset = parse_range_header(resp.headers.get("Range")) or (end_byte + 1)
                    if on_progress is not None:
                        on_progress(offset, total_size)
                    continue

                if resp.status_code == 401:
                    self._refresh_token()
                    continue

                if resp.status_code in (404, 410):
                    consecutive_failures += 1
                    if consecutive_failures >= self.config.max_retries:
                        raise DriveUploadError(
                            f"Sessão resumível expirou repetidamente ao enviar '{remote_name}'."
                        )
                    logger.warning(
                        "Sessão expirou (HTTP %d); reiniciando upload de '%s'...",
                        resp.status_code,
                        remote_name,
                    )
                    session_uri = self._initiate_resumable_session(
                        remote_name,
                        parent_id,
                        mime_type=mime_type,
                        total_size=total_size,
                        existing_file_id=existing_file_id,
                    )
                    if on_session_uri is not None:
                        on_session_uri(session_uri)
                    offset = 0
                    continue

                if resp.status_code in TRANSIENT_HTTP_CODES:
                    consecutive_failures += 1
                    logger.warning(
                        "HTTP %d temporário enviando '%s': %s",
                        resp.status_code,
                        remote_name,
                        resp.text[:300],
                    )
                    if consecutive_failures >= self.config.max_retries:
                        raise DriveUploadError(
                            f"Erro persistente HTTP {resp.status_code} ao enviar '{remote_name}': "
                            f"{resp.text[:400]}"
                        )
                    self._sleep_backoff(consecutive_failures - 1)
                    st, info = self._query_session_offset(session_uri, total_size)
                    if st == "done" and isinstance(info, dict):
                        return self._verify_upload_response(
                            info, expected_md5, total_size, remote_name
                        )
                    if st == "resume" and isinstance(info, int):
                        offset = info
                    continue

                raise DriveUploadError(
                    f"Erro definitivo HTTP {resp.status_code} ao enviar '{remote_name}': "
                    f"{resp.text[:500]}"
                )

        raise DriveUploadError(f"Loop de upload encerrado inesperadamente para '{remote_name}'")
