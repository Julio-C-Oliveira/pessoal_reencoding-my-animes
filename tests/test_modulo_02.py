"""Testes automatizados do Módulo 02 (upload resumível para Google Drive Animes/original)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_02_DIR = REPO_ROOT / "02_upload_google_drive"
for entry in (str(REPO_ROOT), str(MOD_02_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gdrive import (  # noqa: E402
    DRIVE_API_BASE,
    DRIVE_UPLOAD_BASE,
    FOLDER_MIME,
    DriveConfig,
    GoogleDriveClient,
    compute_file_md5,
    parse_range_header,
)
from shared.config import load_batch_config  # noqa: E402


def _load_module_02_main():
    main_path = MOD_02_DIR / "main.py"
    spec = importlib.util.spec_from_file_location("modulo_02_main", main_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULO_02 = _load_module_02_main()


class FakeCreds:
    def __init__(self, token: str = "fake-token") -> None:
        self.token = token
        self.valid = True
        self.expired = False
        self.refresh_token = "fake-refresh"
        self.refresh_count = 0

    def refresh(self, _request: Any) -> None:
        self.refresh_count += 1
        self.token = f"refreshed-token-{self.refresh_count}"
        self.valid = True

    def to_json(self) -> str:
        return json.dumps({"token": self.token, "refresh_token": self.refresh_token})


@dataclass
class FakeResponse:
    status_code: int
    body: Any = None
    headers: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.headers is None:
            self.headers = {}

    @property
    def content(self) -> bytes:
        if self.body is None:
            return b""
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return json.dumps(self.body).encode("utf-8")

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> dict[str, Any]:
        if isinstance(self.body, dict):
            return self.body
        return json.loads(self.text)


class FakeDriveSession:
    """Simula a API v3 do Google Drive (pastas, cota e upload resumível por Range)."""

    def __init__(self, *, free_bytes: int = 100 * 1024**3) -> None:
        self.free_bytes = free_bytes
        self.limit_bytes = 200 * 1024**3
        self.usage_bytes = self.limit_bytes - free_bytes
        self._next_id = 1
        self.items: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.fail_next_put_codes: list[int] = []
        self.corrupt_md5_for_names: set[str] = set()
        self.partial_timeout_count: int = 0
        self.put_calls: int = 0

    def _new_id(self, prefix: str = "id") -> str:
        val = f"{prefix}_{self._next_id}"
        self._next_id += 1
        return val

    def add_existing_file(
        self,
        *,
        name: str,
        parent_id: str,
        content: bytes,
        mime_type: str = "application/octet-stream",
    ) -> str:
        file_id = self._new_id("file")
        self.items[file_id] = {
            "id": file_id,
            "name": name,
            "parents": [parent_id],
            "mimeType": mime_type,
            "size": str(len(content)),
            "md5Checksum": hashlib.md5(content).hexdigest(),
            "content": content,
        }
        return file_id

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> FakeResponse:
        params = params or {}
        headers = headers or {}

        if method == "GET" and url == f"{DRIVE_API_BASE}/about":
            return FakeResponse(
                200,
                {
                    "user": {"emailAddress": "julio@example.com"},
                    "storageQuota": {
                        "limit": str(self.limit_bytes),
                        "usage": str(self.usage_bytes),
                    },
                },
            )

        if method == "GET" and url == f"{DRIVE_API_BASE}/files":
            query = params.get("q", "")
            name_m = re.search(r"name = '([^']+)'", query)
            parent_m = re.search(r"'([^']+)' in parents", query)
            mime_m = re.search(r"mimeType = '([^']+)'", query)
            matches = []
            for item in self.items.values():
                if name_m and item["name"] != name_m.group(1):
                    continue
                if parent_m and parent_m.group(1) not in item["parents"]:
                    continue
                if mime_m and item["mimeType"] != mime_m.group(1):
                    continue
                matches.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "mimeType": item["mimeType"],
                        "size": item.get("size"),
                        "md5Checksum": item.get("md5Checksum"),
                    }
                )
            return FakeResponse(200, {"files": matches})

        if method == "POST" and url == f"{DRIVE_API_BASE}/files":
            assert json is not None
            folder_id = self._new_id("folder")
            parents = list(json.get("parents") or ["root"])
            self.items[folder_id] = {
                "id": folder_id,
                "name": json["name"],
                "parents": parents,
                "mimeType": json["mimeType"],
            }
            return FakeResponse(200, {"id": folder_id, "name": json["name"]})

        if url.startswith(f"{DRIVE_UPLOAD_BASE}/files"):
            meta = json if json is not None else __import__("json").loads((data or b"{}").decode("utf-8"))
            existing_id = None
            if method == "PATCH":
                existing_id = url.split("/files/", 1)[1].split("?", 1)[0]
            session_id = self._new_id("sess")
            session_uri = f"https://upload.fake/session/{session_id}"
            self.sessions[session_uri] = {
                "name": meta["name"],
                "parents": list(meta.get("parents") or ["root"]),
                "mime_type": headers.get("X-Upload-Content-Type", "application/octet-stream"),
                "total_size": int(headers.get("X-Upload-Content-Length", "0")),
                "existing_id": existing_id,
                "buf": bytearray(),
            }
            return FakeResponse(200, {}, headers={"Location": session_uri})

        raise AssertionError(f"Requisição inesperada: {method} {url}")

    def put(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: Any = None,
    ) -> FakeResponse:
        headers = headers or {}
        data = data or b""
        self.put_calls += 1

        if url not in self.sessions:
            return FakeResponse(404, "Session not found")

        sess = self.sessions[url]
        content_range = headers.get("Content-Range", "")

        # Consulta de offset (bytes */<total>)
        if content_range.startswith("bytes */"):
            uploaded = len(sess["buf"])
            if uploaded == 0:
                return FakeResponse(308, "")
            return FakeResponse(308, "", headers={"Range": f"bytes=0-{uploaded - 1}"})

        if self.fail_next_put_codes:
            code = self.fail_next_put_codes.pop(0)
            return FakeResponse(code, f"Simulated HTTP {code}")

        if content_range.startswith("bytes "):
            range_spec, total_str = content_range[len("bytes ") :].split("/", 1)
            start_str, end_str = range_spec.split("-", 1)
            start = int(start_str)
            end = int(end_str)
            total = int(total_str)
            assert start == len(sess["buf"]), f"Offset inesperado: {start} != {len(sess['buf'])}"
            assert end - start + 1 == len(data)
            if self.partial_timeout_count > 0:
                self.partial_timeout_count -= 1
                # Simula write timeout após entregar metade do bloco ao servidor
                sess["buf"].extend(data[: len(data) // 2])
                raise OSError("The write operation timed out")
            sess["buf"].extend(data)
            if len(sess["buf"]) < total:
                return FakeResponse(
                    308,
                    "",
                    headers={"Range": f"bytes=0-{len(sess['buf']) - 1}"},
                )
        else:
            # Arquivo vazio (0 bytes)
            sess["buf"].extend(data)

        # Upload completo: persiste arquivo no fake Drive
        content = bytes(sess["buf"])
        file_id = sess["existing_id"] or self._new_id("file")
        md5_hex = (
            "0" * 32
            if sess["name"] in self.corrupt_md5_for_names
            else hashlib.md5(content).hexdigest()
        )
        parents = (
            self.items[file_id]["parents"]
            if sess["existing_id"] and file_id in self.items
            else sess["parents"]
        )
        self.items[file_id] = {
            "id": file_id,
            "name": sess["name"],
            "parents": parents,
            "mimeType": sess["mime_type"],
            "size": str(len(content)),
            "md5Checksum": md5_hex,
            "content": content,
        }
        return FakeResponse(
            200,
            {
                "id": file_id,
                "name": sess["name"],
                "size": str(len(content)),
                "md5Checksum": md5_hex,
            },
        )


class TestModulo02Upload(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.entrada = self.root / "entrada"
        self.enviados = self.root / "enviados"
        self.state_dir = self.root / "state"
        self.registry_path = self.root / "registro" / "historico_envios.json"
        self.entrada.mkdir()
        self.enviados.mkdir()
        self.state_dir.mkdir()

        self.env_file = self.root / ".env"
        self.env_file.write_text(
            "\n".join(
                [
                    "GOOGLE_CLIENT_ID=fake-id.apps.googleusercontent.com",
                    "GOOGLE_CLIENT_SECRET=fake-secret",
                    "GDRIVE_ROOT_FOLDER_NAME=Animes",
                    "GDRIVE_SUBFOLDER_NAME=original",
                    "UPLOAD_CHUNK_MB=1",
                    "MAX_RETRIES=4",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (self.state_dir / "token.json").write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _criar_pacote(self, nome: str, conteudo: bytes, *, incluir_meta: bool = True) -> tuple[Path, Path | None]:
        gpg_path = self.entrada / f"{nome}.tar.gpg"
        gpg_path.write_bytes(conteudo)
        meta_path: Path | None = None
        if incluir_meta:
            meta_path = self.entrada / f"{nome}.meta.json"
            meta = {
                "versao_schema": 1,
                "nome_pasta": nome,
                "arquivo_criptografado": gpg_path.name,
                "caminho_origem": f"/mnt/animes/{nome}",
                "tamanho_original_bytes": len(conteudo),
                "total_arquivos": 1,
                "tamanho_criptografado_bytes": len(conteudo),
                "sha256_criptografado": hashlib.sha256(conteudo).hexdigest(),
                "md5_criptografado": hashlib.md5(conteudo).hexdigest(),
            }
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return gpg_path, meta_path

    def _make_factory(self, fake_session: FakeDriveSession):
        def _factory(drive_config: DriveConfig) -> GoogleDriveClient:
            return GoogleDriveClient(
                drive_config,
                session=fake_session,
                creds=FakeCreds(),
                sleep_fn=lambda _s: None,
            )

        return _factory

    def test_default_output_do_modulo_01_aponta_para_modulo_02_entrada(self) -> None:
        cfg_file = self.root / "pastas.json"
        cfg_file.write_text(json.dumps({"pastas": []}), encoding="utf-8")
        batch = load_batch_config(cfg_file, repo_root=REPO_ROOT)
        self.assertEqual(batch.pasta_saida, REPO_ROOT / "02_upload_google_drive" / "entrada")

    def test_parse_range_header(self) -> None:
        self.assertEqual(parse_range_header(None), 0)
        self.assertEqual(parse_range_header("bytes=0-1048575"), 1048576)

    def test_upload_cria_animes_original_em_multiplos_blocos_com_retry_e_move_para_enviados(self) -> None:
        # 2.5 MiB com chunk de 1 MiB -> 3 blocos, com 503 simulado no meio
        conteudo = os.urandom(int(2.5 * 1024 * 1024))
        gpg_path, meta_path = self._criar_pacote("Frieren", conteudo)

        fake_session = FakeDriveSession()
        fake_session.fail_next_put_codes = [503]
        # 5 timeouts parciais consecutivos (> max_retries=4): como há progresso real, não pode abortar!
        fake_session.partial_timeout_count = 5

        rc = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "upload",
                "--entrada",
                str(self.entrada),
                "--enviados",
                str(self.enviados),
                "--registro",
                str(self.registry_path),
            ],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 0)

        # Verifica criação das pastas Animes (em root) -> original (em Animes)
        pastas_animes = [
            it
            for it in fake_session.items.values()
            if it["mimeType"] == FOLDER_MIME and it["name"] == "Animes" and "root" in it["parents"]
        ]
        self.assertEqual(len(pastas_animes), 1)
        animes_id = pastas_animes[0]["id"]

        pastas_original = [
            it
            for it in fake_session.items.values()
            if it["mimeType"] == FOLDER_MIME and it["name"] == "original" and animes_id in it["parents"]
        ]
        self.assertEqual(len(pastas_original), 1)
        original_id = pastas_original[0]["id"]

        # Verifica arquivos enviados dentro de Animes/original
        arquivos_remotos = {
            it["name"]: it
            for it in fake_session.items.values()
            if it["mimeType"] != FOLDER_MIME and original_id in it["parents"]
        }
        self.assertIn("Frieren.tar.gpg", arquivos_remotos)
        self.assertIn("Frieren.meta.json", arquivos_remotos)
        self.assertEqual(arquivos_remotos["Frieren.tar.gpg"]["content"], conteudo)

        # Verifica movimentação local de entrada/ -> enviados/
        self.assertFalse(gpg_path.exists())
        assert meta_path is not None
        self.assertFalse(meta_path.exists())
        self.assertTrue((self.enviados / "Frieren.tar.gpg").is_file())
        enviado_meta = self.enviados / "Frieren.meta.json"
        self.assertTrue(enviado_meta.is_file())

        meta_data = json.loads(enviado_meta.read_text(encoding="utf-8"))
        self.assertEqual(meta_data["upload_gdrive"]["pasta_remota"], "Animes/original")
        self.assertEqual(
            meta_data["upload_gdrive"]["drive_file_id"],
            arquivos_remotos["Frieren.tar.gpg"]["id"],
        )
        self.assertEqual(
            meta_data["upload_gdrive"]["md5_verificado"],
            hashlib.md5(conteudo).hexdigest(),
        )

        # Sessão resumível deve ter sido limpa após conclusão
        sessions_data = json.loads((self.state_dir / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(sessions_data, {})

    def test_falha_integridade_md5_mantem_arquivo_em_entrada(self) -> None:
        gpg_path, meta_path = self._criar_pacote("Corrompido", b"dados-originais")
        fake_session = FakeDriveSession()
        fake_session.corrupt_md5_for_names.add("Corrompido.tar.gpg")

        rc = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "upload",
                "--entrada",
                str(self.entrada),
                "--enviados",
                str(self.enviados),
                "--registro",
                str(self.registry_path),
            ],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 1)
        # Arquivo DEVE continuar em entrada/ quando há divergência de MD5
        self.assertTrue(gpg_path.is_file())
        assert meta_path is not None
        self.assertTrue(meta_path.is_file())
        self.assertFalse((self.enviados / "Corrompido.tar.gpg").exists())

    def test_idempotencia_quando_arquivo_ja_existe_integro_no_drive(self) -> None:
        conteudo = b"anime-ja-enviado-antes"
        gpg_path, _meta = self._criar_pacote("Monster", conteudo, incluir_meta=False)

        fake_session = FakeDriveSession()
        animes_id = fake_session.request(
            "POST", f"{DRIVE_API_BASE}/files", json={"name": "Animes", "mimeType": FOLDER_MIME}
        ).json()["id"]
        original_id = fake_session.request(
            "POST",
            f"{DRIVE_API_BASE}/files",
            json={"name": "original", "mimeType": FOLDER_MIME, "parents": [animes_id]},
        ).json()["id"]
        fake_session.add_existing_file(name="Monster.tar.gpg", parent_id=original_id, content=conteudo)

        rc = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "upload",
                "--entrada",
                str(self.entrada),
                "--enviados",
                str(self.enviados),
                "--registro",
                str(self.registry_path),
            ],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 0)
        # Zero PUTs de upload porque já existia com mesmo tamanho e MD5
        self.assertEqual(fake_session.put_calls, 0)
        self.assertFalse(gpg_path.exists())
        self.assertTrue((self.enviados / "Monster.tar.gpg").is_file())

    def test_espaco_insuficiente_no_drive_aborta_item_e_mantem_local(self) -> None:
        gpg_path, _ = self._criar_pacote("Grande", b"x" * 2048, incluir_meta=False)
        fake_session = FakeDriveSession(free_bytes=512)

        rc = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "upload",
                "--entrada",
                str(self.entrada),
                "--enviados",
                str(self.enviados),
                "--registro",
                str(self.registry_path),
            ],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(fake_session.put_calls, 0)
        self.assertTrue(gpg_path.is_file())

    def test_dry_run_e_status(self) -> None:
        gpg_path, _ = self._criar_pacote("SteinsGate", b"el-psy-kongroo")
        self.assertEqual(compute_file_md5(gpg_path), hashlib.md5(b"el-psy-kongroo").hexdigest())

        rc_dry = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "upload",
                "--entrada",
                str(self.entrada),
                "--enviados",
                str(self.enviados),
                "--registro",
                str(self.registry_path),
                "--dry-run",
            ]
        )
        self.assertEqual(rc_dry, 0)
        self.assertTrue(gpg_path.is_file())
        self.assertFalse((self.enviados / "SteinsGate.tar.gpg").exists())

        fake_session = FakeDriveSession()
        rc_status = MODULO_02.run_cli(
            [
                "--env",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                "status",
                "--entrada",
                str(self.entrada),
            ],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc_status, 0)


if __name__ == "__main__":
    unittest.main()
