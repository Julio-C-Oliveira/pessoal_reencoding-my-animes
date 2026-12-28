"""Testes automatizados do Módulo 05 (download em streaming de animes reencodados)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_02_DIR = REPO_ROOT / "02_upload_google_drive"
MOD_05_DIR = REPO_ROOT / "05_download_reencodados"
for entry in (str(REPO_ROOT), str(MOD_02_DIR), str(MOD_05_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gdrive import DRIVE_API_BASE, FOLDER_MIME, DriveConfig, GoogleDriveClient  # noqa: E402


def _load_module_05_main():
    main_path = MOD_05_DIR / "main.py"
    spec = importlib.util.spec_from_file_location("modulo_05_main", main_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULO_05 = _load_module_05_main()


def _empacotar_tar_gpg(pasta_origem: Path, destino_gpg: Path, passphrase: str) -> bytes:
    """Gera um .tar.gpg real (tar puro | gpg AES256 -z 0) igual aos Módulos 01 e 03."""
    tar_proc = subprocess.Popen(
        ["tar", "--sort=name", "-C", str(pasta_origem.parent), "-cf", "-", pasta_origem.name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    r_fd, w_fd = os.pipe()
    gpg_proc = subprocess.Popen(
        [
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
            str(destino_gpg),
        ],
        stdin=tar_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=(r_fd,),
    )
    assert tar_proc.stdout is not None
    tar_proc.stdout.close()
    os.close(r_fd)
    with os.fdopen(w_fd, "wb") as pw:
        pw.write(passphrase.encode("utf-8") + b"\n")
        pw.flush()

    _, gpg_err = gpg_proc.communicate()
    _, tar_err = tar_proc.communicate()
    if tar_proc.returncode != 0 or gpg_proc.returncode != 0:
        raise RuntimeError(f"Erro criando .tar.gpg: tar={tar_err!r} gpg={gpg_err!r}")
    return destino_gpg.read_bytes()


class FakeCreds:
    def __init__(self) -> None:
        self.token = "tok"
        self.valid = True
        self.expired = False
        self.refresh_token = "ref"

    def refresh(self, _req: Any) -> None:
        self.valid = True

    def to_json(self) -> str:
        return "{}"


class FakeStreamResponse:
    """Simula requests.Response com suporte a stream=True, iter_content e queda no meio."""

    def __init__(
        self,
        status_code: int,
        payload: bytes | dict[str, Any] | str,
        *,
        drop_after_bytes: int | None = None,
        on_bytes_yielded=None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._drop_after = drop_after_bytes
        self._on_bytes_yielded = on_bytes_yielded
        self.closed = False

    @property
    def content(self) -> bytes:
        if isinstance(self._payload, bytes):
            return self._payload
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        return json.dumps(self._payload).encode("utf-8")

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> dict[str, Any]:
        assert isinstance(self._payload, dict)
        return self._payload

    def iter_content(self, chunk_size: int = 65536) -> Iterator[bytes]:
        data = self.content
        pos = 0
        yielded = 0
        while pos < len(data):
            if self.closed:
                return
            piece = data[pos : pos + chunk_size]
            if self._drop_after is not None and yielded + len(piece) > self._drop_after:
                restante = self._drop_after - yielded
                if restante > 0:
                    sub = piece[:restante]
                    yielded += len(sub)
                    if self._on_bytes_yielded:
                        self._on_bytes_yielded(len(sub))
                    yield sub
                raise OSError("Simulated mid-stream connection reset")
            pos += len(piece)
            yielded += len(piece)
            if self._on_bytes_yielded:
                self._on_bytes_yielded(len(piece))
            yield piece

    def close(self) -> None:
        self.closed = True


class FakeDriveDownloadSession:
    """Simula Google Drive API v3 para listagem paginada e download em streaming com Range."""

    def __init__(self) -> None:
        self._next_id = 1
        self.items: dict[str, dict[str, Any]] = {}
        self.media_requests: list[tuple[str, str | None]] = []
        self.bytes_served_by_id: dict[str, int] = {}
        self.fail_next_media_codes: list[int] = []
        self.drop_next_stream_after: list[int] = []
        self.list_page_size_override: int | None = None

    def _new_id(self, prefix: str = "id") -> str:
        val = f"{prefix}_{self._next_id}"
        self._next_id += 1
        return val

    def add_folder(self, name: str, parent_id: str = "root") -> str:
        fid = self._new_id("folder")
        self.items[fid] = {
            "id": fid,
            "name": name,
            "parents": [parent_id],
            "mimeType": FOLDER_MIME,
        }
        return fid

    def add_file(
        self,
        name: str,
        parent_id: str,
        content: bytes,
        *,
        mime_type: str = "application/octet-stream",
        md5_override: str | None = None,
    ) -> str:
        fid = self._new_id("file")
        self.items[fid] = {
            "id": fid,
            "name": name,
            "parents": [parent_id],
            "mimeType": mime_type,
            "size": str(len(content)),
            "md5Checksum": md5_override or hashlib.md5(content).hexdigest(),
            "modifiedTime": "2026-12-27T10:00:00Z",
            "content": content,
        }
        return fid

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        **_kwargs: Any,
    ) -> FakeStreamResponse:
        params = params or {}
        headers = headers or {}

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
                        "modifiedTime": item.get("modifiedTime"),
                    }
                )

            if self.list_page_size_override and name_m is None:
                start = int(params.get("pageToken", "0"))
                end = start + self.list_page_size_override
                page = matches[start:end]
                body: dict[str, Any] = {"files": page}
                if end < len(matches):
                    body["nextPageToken"] = str(end)
                return FakeStreamResponse(200, body)

            return FakeStreamResponse(200, {"files": matches})

        if method == "GET" and url.startswith(f"{DRIVE_API_BASE}/files/") and params.get("alt") == "media":
            file_id = url.rsplit("/", 1)[-1]
            range_header = headers.get("Range")
            self.media_requests.append((file_id, range_header))

            if self.fail_next_media_codes:
                code = self.fail_next_media_codes.pop(0)
                return FakeStreamResponse(code, f"Simulated HTTP {code}")

            item = self.items.get(file_id)
            if item is None:
                return FakeStreamResponse(404, "Not found")

            raw: bytes = item["content"]
            status = 200
            if range_header and range_header.startswith("bytes="):
                start_str = range_header[len("bytes=") :].split("-", 1)[0]
                offset = int(start_str)
                if offset >= len(raw):
                    return FakeStreamResponse(416, "Range Not Satisfiable")
                raw = raw[offset:]
                status = 206

            drop_after = self.drop_next_stream_after.pop(0) if (stream and self.drop_next_stream_after) else None

            def _record(n: int, _fid: str = file_id) -> None:
                self.bytes_served_by_id[_fid] = self.bytes_served_by_id.get(_fid, 0) + n

            if not stream:
                _record(len(raw))
                return FakeStreamResponse(status, raw)
            return FakeStreamResponse(status, raw, drop_after_bytes=drop_after, on_bytes_yielded=_record)

        raise AssertionError(f"Requisição inesperada: {method} {url} params={params}")


class TestModulo05Download(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.gnupg_home = self.root / ".gnupg"
        self.gnupg_home.mkdir(mode=0o700)
        self._env_patch = mock.patch.dict(
            os.environ,
            {"GNUPGHOME": str(self.gnupg_home)},
            clear=False,
        )
        self._env_patch.start()
        os.environ.pop("ANIME_CRYPTO_PASSPHRASE", None)

        self.passphrase = "SenhaDownload#2026!"
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        (self.state_dir / "token.json").write_text("{}", encoding="utf-8")

        self.destino_dir = self.root / "animes_baixados"
        self.env_file = self.root / ".env"
        self.env_file.write_text(
            "\n".join(
                [
                    f'ANIME_CRYPTO_PASSPHRASE="{self.passphrase}"',
                    "GOOGLE_CLIENT_ID=fake-id",
                    "GOOGLE_CLIENT_SECRET=fake-secret",
                    "GDRIVE_ROOT_FOLDER_NAME=Animes",
                    "GDRIVE_REENCODED_SUBFOLDER_NAME=reencodados",
                    "MAX_RETRIES=5",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        self.fake_session = FakeDriveDownloadSession()
        self.animes_id = self.fake_session.add_folder("Animes", parent_id="root")
        self.original_id = self.fake_session.add_folder("original", parent_id=self.animes_id)
        self.reencodados_id = self.fake_session.add_folder("reencodados", parent_id=self.animes_id)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_factory(self):
        def _factory(drive_config: DriveConfig) -> GoogleDriveClient:
            return GoogleDriveClient(
                drive_config,
                session=self.fake_session,
                creds=FakeCreds(),
                sleep_fn=lambda _s: None,
            )

        return _factory

    def _base_args(self) -> list[str]:
        return [
            "--env",
            str(self.env_file),
            "--state-dir",
            str(self.state_dir),
            "--destino",
            str(self.destino_dir),
        ]

    def _publicar_anime_no_drive(
        self,
        nome_anime: str,
        arquivos: dict[str, bytes],
        *,
        incluir_meta: bool = True,
        md5_override: str | None = None,
    ) -> tuple[str, bytes]:
        pasta_src = self.root / "src" / nome_anime
        pasta_src.mkdir(parents=True, exist_ok=True)
        for rel, content in arquivos.items():
            alvo = pasta_src / rel
            alvo.parent.mkdir(parents=True, exist_ok=True)
            alvo.write_bytes(content)

        tar_local = self.root / f"{nome_anime}.tar.gpg"
        tar_bytes = _empacotar_tar_gpg(pasta_src, tar_local, self.passphrase)

        tar_file_id = self.fake_session.add_file(
            f"{nome_anime}.tar.gpg",
            self.reencodados_id,
            tar_bytes,
            md5_override=md5_override,
        )

        if incluir_meta:
            episodios_meta = []
            for rel, content in arquivos.items():
                if rel.endswith(".mkv"):
                    episodios_meta.append(
                        {
                            "arquivo_relativo_origem": rel,
                            "arquivo_relativo_saida": rel,
                            "tamanho_final_bytes": len(content),
                            "acao_video": "av1",
                            "codec_video_depois": "av1",
                            "crf_escolhido": 28.0,
                            "vmaf_estimado": 95.5,
                            "ganho_percent": 42.3,
                        }
                    )
            meta = {
                "versao_schema": 1,
                "nome_pasta": nome_anime,
                "arquivo_criptografado": f"{nome_anime}.tar.gpg",
                "tamanho_criptografado_bytes": len(tar_bytes),
                "sha256_criptografado": hashlib.sha256(tar_bytes).hexdigest(),
                "md5_criptografado": hashlib.md5(tar_bytes).hexdigest(),
                "relatorio_reencode": {
                    "ganho_tar_percent": 40.0,
                    "episodios": episodios_meta,
                },
            }
            self.fake_session.add_file(
                f"{nome_anime}.meta.json",
                self.reencodados_id,
                json.dumps(meta, indent=2).encode("utf-8"),
                mime_type="application/json",
            )

        return tar_file_id, tar_bytes

    def test_listar_paginado_e_ignorar_nao_tar(self) -> None:
        self._publicar_anime_no_drive("Frieren", {"ep01.mkv": b"ep1"})
        self._publicar_anime_no_drive("Monster", {"ep01.mkv": b"ep1"})
        self.fake_session.add_file("relatorio_reencode.md", self.reencodados_id, b"# Relatorio")
        self.fake_session.add_file("Outro.nao_compensou.json", self.reencodados_id, b"{}")
        self.fake_session.list_page_size_override = 2

        rc = MODULO_05.run_cli(
            self._base_args() + ["--listar"],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake_session.media_requests), 0)

    def test_interativo_baixar_somente_um_episodio_com_parada_antecipada_e_idempotencia(self) -> None:
        # ep01 pequeno no início; ep02 e ep03 grandes (~2 MiB cada) depois -> deve parar cedo!
        ep01_data = os.urandom(128 * 1024)
        ep02_data = os.urandom(2 * 1024 * 1024)
        ep03_data = os.urandom(2 * 1024 * 1024)
        tar_id, tar_bytes = self._publicar_anime_no_drive(
            "Frieren",
            {
                "ep01.mkv": ep01_data,
                "ep02.mkv": ep02_data,
                "ep03.mkv": ep03_data,
                "extras/info.txt": b"extra",
            },
        )

        # Menu interativo: anime 1 -> opção 2 (somente 1 episódio) -> episódio 1
        respostas = iter(["1", "2", "1"])
        rc = MODULO_05.run_cli(
            self._base_args(),
            client_factory=self._make_factory(),
            input_fn=lambda _prompt: next(respostas),
        )
        self.assertEqual(rc, 0)

        ep01_out = self.destino_dir / "Frieren" / "ep01.mkv"
        self.assertTrue(ep01_out.is_file())
        self.assertEqual(ep01_out.read_bytes(), ep01_data)
        self.assertFalse((self.destino_dir / "Frieren" / "ep02.mkv").exists())
        self.assertFalse((self.destino_dir / "Frieren" / "ep03.mkv").exists())
        self.assertFalse((self.destino_dir / "Frieren.tar.gpg").exists())

        # Confirma que interrompeu o stream antes de baixar o .tar.gpg inteiro (~4.1 MiB)
        served = self.fake_session.bytes_served_by_id.get(tar_id, 0)
        self.assertGreater(served, 0)
        self.assertLess(served, len(tar_bytes))

        # Segunda tentativa do mesmo episódio sem --force deve pular sem baixar nada do .tar.gpg!
        reqs_antes = len([r for r in self.fake_session.media_requests if r[0] == tar_id])
        rc_skip = MODULO_05.run_cli(
            self._base_args() + ["--anime", "Frieren", "--episodio", "1"],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc_skip, 0)
        reqs_depois = len([r for r in self.fake_session.media_requests if r[0] == tar_id])
        self.assertEqual(reqs_depois, reqs_antes)

    def test_interativo_baixar_todos_com_queda_de_rede_retomada_range_e_md5(self) -> None:
        ep01 = os.urandom(300 * 1024)
        ep02 = os.urandom(350 * 1024)
        notas = b"Notas do fansub preservadas\n"
        tar_id, _ = self._publicar_anime_no_drive(
            "SteinsGate",
            {
                "S01/ep01.mkv": ep01,
                "S01/ep02.mkv": ep02,
                "info/notas.txt": notas,
            },
        )

        # Simula HTTP 503 inicial + queda de conexão no meio do stream (deve retomar via Range)
        self.fake_session.fail_next_media_codes = [503]
        self.fake_session.drop_next_stream_after = [200 * 1024]

        # Menu interativo: anime 1 -> opção 1 (TODOS os episódios)
        respostas = iter(["1", "1"])
        rc = MODULO_05.run_cli(
            self._base_args(),
            client_factory=self._make_factory(),
            input_fn=lambda _prompt: next(respostas),
        )
        self.assertEqual(rc, 0)

        self.assertEqual((self.destino_dir / "SteinsGate" / "S01" / "ep01.mkv").read_bytes(), ep01)
        self.assertEqual((self.destino_dir / "SteinsGate" / "S01" / "ep02.mkv").read_bytes(), ep02)
        self.assertEqual((self.destino_dir / "SteinsGate" / "info" / "notas.txt").read_bytes(), notas)

        # Verifica que houve retomada via Range para o tar_id
        ranges_tar = [rng for fid, rng in self.fake_session.media_requests if fid == tar_id and rng]
        self.assertTrue(any(r.startswith("bytes=") for r in ranges_tar))

    def test_sem_meta_json_permite_baixar_episodio_por_nome(self) -> None:
        ep01 = b"conteudo-ep01"
        ep02 = b"conteudo-ep02"
        self._publicar_anime_no_drive(
            "AnimeSemMeta",
            {"ep01.mkv": ep01, "ep02.mkv": ep02},
            incluir_meta=False,
        )

        respostas = iter(["1", "2", "ep02"])
        rc = MODULO_05.run_cli(
            self._base_args(),
            client_factory=self._make_factory(),
            input_fn=lambda _prompt: next(respostas),
        )
        self.assertEqual(rc, 0)
        self.assertEqual((self.destino_dir / "AnimeSemMeta" / "ep02.mkv").read_bytes(), ep02)
        self.assertFalse((self.destino_dir / "AnimeSemMeta" / "ep01.mkv").exists())

    def test_senha_errada_e_md5_corrompido_retornam_erro(self) -> None:
        self._publicar_anime_no_drive("AnimeOK", {"ep01.mkv": b"dados-secretos"})

        env_errado = self.root / ".env.errado"
        env_errado.write_text(
            "\n".join(
                [
                    'ANIME_CRYPTO_PASSPHRASE="senha-totalmente-errada"',
                    "GOOGLE_CLIENT_ID=fake-id",
                    "GOOGLE_CLIENT_SECRET=fake-secret",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        rc_pass = MODULO_05.run_cli(
            [
                "--env",
                str(env_errado),
                "--state-dir",
                str(self.state_dir),
                "--destino",
                str(self.destino_dir),
                "--anime",
                "AnimeOK",
                "--todos",
            ],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc_pass, 1)

        # Agora testa divergência de MD5 no download completo
        self._publicar_anime_no_drive(
            "AnimeCorrompido",
            {"ep01.mkv": b"dados"},
            md5_override="0" * 32,
        )
        rc_md5 = MODULO_05.run_cli(
            self._base_args() + ["--anime", "AnimeCorrompido", "--todos"],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc_md5, 1)

    def test_cancelamento_no_menu_sai_sem_baixar(self) -> None:
        self._publicar_anime_no_drive("Frieren", {"ep01.mkv": b"ep1"})
        rc = MODULO_05.run_cli(
            self._base_args(),
            client_factory=self._make_factory(),
            input_fn=lambda _prompt: "0",
        )
        self.assertEqual(rc, 0)
        self.assertFalse(self.destino_dir.exists())

    def test_interativo_comparacao_baixa_original_e_reencodado_com_parada_antecipada(self) -> None:
        orig_ep01 = os.urandom(300 * 1024)
        orig_ep02 = os.urandom(2 * 1024 * 1024)
        reenc_ep01 = os.urandom(120 * 1024)
        reenc_ep02 = os.urandom(1500 * 1024)

        # Publica ORIGINAL em Animes/original (com extensão .mp4 na subpasta S01/)
        pasta_orig_src = self.root / "src_orig" / "CodeGeass"
        (pasta_orig_src / "S01").mkdir(parents=True)
        (pasta_orig_src / "S01" / "ep01.mp4").write_bytes(orig_ep01)
        (pasta_orig_src / "S01" / "ep02.mp4").write_bytes(orig_ep02)
        tar_orig_bytes = _empacotar_tar_gpg(
            pasta_orig_src, self.root / "CodeGeass_orig.tar.gpg", self.passphrase
        )
        orig_tar_id = self.fake_session.add_file("CodeGeass.tar.gpg", self.original_id, tar_orig_bytes)

        # Publica REENCODADO em Animes/reencodados (convertido para .mkv na mesma subpasta S01/)
        pasta_reenc_src = self.root / "src_reenc" / "CodeGeass"
        (pasta_reenc_src / "S01").mkdir(parents=True)
        (pasta_reenc_src / "S01" / "ep01.mkv").write_bytes(reenc_ep01)
        (pasta_reenc_src / "S01" / "ep02.mkv").write_bytes(reenc_ep02)
        tar_reenc_bytes = _empacotar_tar_gpg(
            pasta_reenc_src, self.root / "CodeGeass_reenc.tar.gpg", self.passphrase
        )
        reenc_tar_id = self.fake_session.add_file("CodeGeass.tar.gpg", self.reencodados_id, tar_reenc_bytes)

        meta = {
            "versao_schema": 1,
            "nome_pasta": "CodeGeass",
            "arquivo_criptografado": "CodeGeass.tar.gpg",
            "arquivo_original": "CodeGeass.tar.gpg",
            "tamanho_criptografado_bytes": len(tar_reenc_bytes),
            "sha256_criptografado": hashlib.sha256(tar_reenc_bytes).hexdigest(),
            "md5_criptografado": hashlib.md5(tar_reenc_bytes).hexdigest(),
            "relatorio_reencode": {
                "ganho_tar_percent": 32.0,
                "episodios": [
                    {
                        "arquivo_relativo_origem": "S01/ep01.mp4",
                        "arquivo_relativo_saida": "S01/ep01.mkv",
                        "tamanho_original_bytes": len(orig_ep01),
                        "tamanho_final_bytes": len(reenc_ep01),
                        "acao_video": "av1",
                        "codec_video_antes": "h264",
                        "codec_video_depois": "av1",
                        "crf_escolhido": 28.0,
                        "vmaf_estimado": 95.6,
                        "ganho_percent": 60.0,
                    },
                    {
                        "arquivo_relativo_origem": "S01/ep02.mp4",
                        "arquivo_relativo_saida": "S01/ep02.mkv",
                        "tamanho_original_bytes": len(orig_ep02),
                        "tamanho_final_bytes": len(reenc_ep02),
                        "acao_video": "av1",
                        "codec_video_antes": "h264",
                        "codec_video_depois": "av1",
                        "crf_escolhido": 27.0,
                        "vmaf_estimado": 95.4,
                        "ganho_percent": 26.8,
                    },
                ],
            },
        }
        self.fake_session.add_file(
            "CodeGeass.meta.json",
            self.reencodados_id,
            json.dumps(meta, indent=2).encode("utf-8"),
            mime_type="application/json",
        )

        # Menu interativo: anime 1 -> opção 3 (Comparar UM episódio) -> episódio 1
        respostas = iter(["1", "3", "1"])
        rc = MODULO_05.run_cli(
            self._base_args(),
            client_factory=self._make_factory(),
            input_fn=lambda _prompt: next(respostas),
        )
        self.assertEqual(rc, 0)

        out_orig = self.destino_dir / "CodeGeass" / "comparacao" / "S01" / "ep01__ORIGINAL.mp4"
        out_reenc = self.destino_dir / "CodeGeass" / "comparacao" / "S01" / "ep01__REENCODADO.mkv"
        self.assertTrue(out_orig.is_file())
        self.assertTrue(out_reenc.is_file())
        self.assertEqual(out_orig.read_bytes(), orig_ep01)
        self.assertEqual(out_reenc.read_bytes(), reenc_ep01)

        # Ambos os streams devem ter parado antecipadamente antes de baixar o .tar.gpg inteiro
        self.assertLess(self.fake_session.bytes_served_by_id[orig_tar_id], len(tar_orig_bytes))
        self.assertLess(self.fake_session.bytes_served_by_id[reenc_tar_id], len(tar_reenc_bytes))

        # Nova execução via --comparar 1 sem --force deve pular ambos sem baixar nenhum byte dos .tar.gpg
        reqs_antes = len(
            [r for r in self.fake_session.media_requests if r[0] in {orig_tar_id, reenc_tar_id}]
        )
        rc_skip = MODULO_05.run_cli(
            self._base_args() + ["--anime", "CodeGeass", "--comparar", "1"],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc_skip, 0)
        reqs_depois = len(
            [r for r in self.fake_session.media_requests if r[0] in {orig_tar_id, reenc_tar_id}]
        )
        self.assertEqual(reqs_depois, reqs_antes)

    def test_comparacao_falha_rapido_se_original_nao_existir_no_drive(self) -> None:
        reenc_tar_id, _ = self._publicar_anime_no_drive("SemOriginal", {"ep01.mkv": b"ep1"})
        rc = MODULO_05.run_cli(
            self._base_args() + ["--anime", "SemOriginal", "--comparar", "1"],
            client_factory=self._make_factory(),
        )
        self.assertEqual(rc, 1)
        # Não deve desperdiçar banda baixando o reencodado se o original não existe
        self.assertEqual(self.fake_session.bytes_served_by_id.get(reenc_tar_id, 0), 0)

    def test_formatacao_vmaf_novo_e_legado(self) -> None:
        from downloader import EpisodeInfo, RemoteAnime, carregar_detalhes_anime

        ep_novo = EpisodeInfo(
            indice=1,
            caminho_relativo="ep01.mkv",
            tamanho_bytes=150 * 1024 * 1024,
            codec_video="av1",
            crf=24.0,
            vmaf=95.3,
            vmaf_pior_amostra=95.3,
            vmaf_medio=97.6,
            vmaf_p5=95.1,
            ganho_percent=38.5,
        )
        linha_novo = MODULO_05._formatar_linha_episodio(ep_novo)
        self.assertIn("VMAF min 95.3 / méd 97.6", linha_novo)

        ep_legado = EpisodeInfo(
            indice=2,
            caminho_relativo="ep02.mkv",
            tamanho_bytes=120 * 1024 * 1024,
            codec_video="av1",
            crf=28.0,
            vmaf=95.5,
            ganho_percent=42.0,
        )
        linha_legado = MODULO_05._formatar_linha_episodio(ep_legado)
        self.assertIn("VMAF 95.5", linha_legado)
        self.assertNotIn("méd", linha_legado)

        # Verifica leitura do .meta.json novo em obter_detalhes_anime
        meta_novo = {
            "nome_pasta": "AmagiTeste",
            "relatorio_reencode": {
                "ganho_tar_percent": 31.2,
                "episodios": [
                    {
                        "arquivo_relativo_origem": "ep01.mkv",
                        "arquivo_relativo_saida": "ep01.mkv",
                        "tamanho_final_bytes": 1000,
                        "codec_video_depois": "av1",
                        "crf_escolhido": 23,
                        "vmaf_estimado": 95.4,
                        "vmaf_pior_amostra_harmonico": 95.4,
                        "vmaf_medio": 97.8,
                        "vmaf_p5": 95.1,
                        "ganho_percent": 31.2,
                    }
                ],
            },
        }
        meta_id = self.fake_session.add_file(
            "AmagiTeste.meta.json",
            self.reencodados_id,
            json.dumps(meta_novo).encode("utf-8"),
            mime_type="application/json",
        )
        anime_ref = RemoteAnime(
            nome_base="AmagiTeste",
            arquivo_tar="AmagiTeste.tar.gpg",
            drive_file_id="f_tar",
            size_bytes=1000,
            md5_checksum="0" * 32,
            modified_time=None,
            meta_file_id=meta_id,
        )
        from gdrive import load_drive_config

        client = self._make_factory()(
            load_drive_config(env_file=self.env_file, state_dir=self.state_dir)
        )
        detalhes = carregar_detalhes_anime(client, anime_ref)
        self.assertEqual(len(detalhes.episodios), 1)
        ep_lido = detalhes.episodios[0]
        self.assertAlmostEqual(ep_lido.vmaf or 0.0, 95.4)
        self.assertAlmostEqual(ep_lido.vmaf_pior_amostra or 0.0, 95.4)
        self.assertAlmostEqual(ep_lido.vmaf_medio or 0.0, 97.8)
        self.assertAlmostEqual(ep_lido.vmaf_p5 or 0.0, 95.1)


if __name__ == "__main__":
    unittest.main()
