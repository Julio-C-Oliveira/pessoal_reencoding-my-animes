"""Testes automatizados do Módulo 04 (registro permanente e limpeza local segura)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_02_DIR = REPO_ROOT / "02_upload_google_drive"
MOD_04_DIR = REPO_ROOT / "04_limpeza_local"
for entry in (str(REPO_ROOT), str(MOD_02_DIR), str(MOD_04_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gdrive import DRIVE_API_BASE, DriveConfig, GoogleDriveClient  # noqa: E402
from shared.registry import UploadRegistry  # noqa: E402


def _load_module_04_main():
    main_path = MOD_04_DIR / "main.py"
    spec = importlib.util.spec_from_file_location("modulo_04_main", main_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULO_04 = _load_module_04_main()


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


class FakeResp:
    def __init__(self, status_code: int, body: dict[str, Any] | str) -> None:
        self.status_code = status_code
        self._body = body

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8")

    @property
    def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    def json(self) -> dict[str, Any]:
        assert isinstance(self._body, dict)
        return self._body


class FakeVerifySession:
    def __init__(self, files_by_id: dict[str, dict[str, Any]]) -> None:
        self.files_by_id = files_by_id
        self.calls: list[str] = []

    def request(self, method: str, url: str, **_kwargs: Any) -> FakeResp:
        self.calls.append(url)
        if method == "GET" and url.startswith(f"{DRIVE_API_BASE}/files/"):
            file_id = url.rsplit("/", 1)[-1]
            if file_id not in self.files_by_id:
                return FakeResp(404, "Not found")
            return FakeResp(200, self.files_by_id[file_id])
        raise AssertionError(f"Requisição inesperada: {method} {url}")


class TestModulo04Limpeza(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.animes_dir = self.root / "animes"
        self.enviados_dir = self.root / "enviados"
        self.metas_arq_dir = self.root / "registro" / "metas"
        self.registry_path = self.root / "registro" / "historico_envios.json"
        self.state_dir = self.root / "state"
        self.animes_dir.mkdir(parents=True)
        self.enviados_dir.mkdir(parents=True)
        self.state_dir.mkdir(parents=True)

        self.env_file = self.root / ".env"
        self.env_file.write_text(
            "GOOGLE_CLIENT_ID=id\nGOOGLE_CLIENT_SECRET=sec\n",
            encoding="utf-8",
        )
        (self.state_dir / "token.json").write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _criar_enviado_pronto(
        self,
        nome: str,
        *,
        drive_file_id: str = "drive_123",
        origem_bytes: bytes = b"video-original-grande",
        tar_bytes: bytes = b"tar-criptografado-conteudo",
    ) -> tuple[Path, Path, Path, str]:
        pasta_orig = self.animes_dir / nome
        pasta_orig.mkdir(parents=True, exist_ok=True)
        (pasta_orig / "ep01.mkv").write_bytes(origem_bytes)

        tar_path = self.enviados_dir / f"{nome}.tar.gpg"
        tar_path.write_bytes(tar_bytes)
        md5_tar = hashlib.md5(tar_bytes).hexdigest()

        meta_path = self.enviados_dir / f"{nome}.meta.json"
        meta = {
            "versao_schema": 1,
            "nome_pasta": nome,
            "arquivo_criptografado": tar_path.name,
            "caminho_origem": str(pasta_orig),
            "tamanho_original_bytes": len(origem_bytes),
            "tamanho_criptografado_bytes": len(tar_bytes),
            "sha256_criptografado": hashlib.sha256(tar_bytes).hexdigest(),
            "md5_criptografado": md5_tar,
            "upload_gdrive": {
                "drive_file_id": drive_file_id,
                "pasta_remota": "Animes/original",
                "md5_verificado": md5_tar,
                "enviado_em": "2026-12-26T14:30:00-03:00",
            },
        }
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return pasta_orig, tar_path, meta_path, md5_tar

    def _make_factory(self, fake_session: FakeVerifySession):
        def _factory(drive_config: DriveConfig) -> GoogleDriveClient:
            return GoogleDriveClient(
                drive_config,
                session=fake_session,
                creds=FakeCreds(),
                sleep_fn=lambda _s: None,
            )

        return _factory

    def _base_args(self) -> list[str]:
        return [
            "--registro",
            str(self.registry_path),
            "--enviados",
            str(self.enviados_dir),
            "--metas-arquivo",
            str(self.metas_arq_dir),
            "--env",
            str(self.env_file),
            "--state-dir",
            str(self.state_dir),
        ]

    def test_simulacao_nao_apaga_e_executar_limpa_e_nao_repete(self) -> None:
        pasta_orig, tar_path, meta_path, md5_tar = self._criar_enviado_pronto("AbsoluteDuo")
        fake_session = FakeVerifySession(
            {
                "drive_123": {
                    "id": "drive_123",
                    "name": "AbsoluteDuo.tar.gpg",
                    "trashed": False,
                    "size": str(tar_path.stat().st_size),
                    "md5Checksum": md5_tar,
                }
            }
        )

        # 1) Modo padrão (simulação): sincroniza enviados/, verifica Drive, mas NÃO apaga nada
        rc_sim = MODULO_04.run_cli(self._base_args(), client_factory=self._make_factory(fake_session))
        self.assertEqual(rc_sim, 0)
        self.assertTrue(pasta_orig.is_dir())
        self.assertTrue(tar_path.is_file())
        self.assertEqual(len(fake_session.calls), 1)

        # 2) --executar cancelado na confirmação interativa: NÃO apaga nada
        rc_cancel = MODULO_04.run_cli(
            self._base_args() + ["--executar"],
            client_factory=self._make_factory(fake_session),
            confirmar_fn=lambda _cands: False,
        )
        self.assertEqual(rc_cancel, 0)
        self.assertTrue(pasta_orig.is_dir())
        self.assertTrue(tar_path.is_file())

        # 3) --executar --sim: apaga .tar.gpg e pasta original, arquiva .meta.json e marca como limpo
        rc_exec = MODULO_04.run_cli(
            self._base_args() + ["--executar", "--sim"],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc_exec, 0)
        self.assertFalse(pasta_orig.exists())
        self.assertFalse(tar_path.exists())
        self.assertFalse(meta_path.exists())
        self.assertTrue((self.metas_arq_dir / "AbsoluteDuo.meta.json").is_file())

        reg = UploadRegistry(self.registry_path)
        item = reg.get("AbsoluteDuo.tar.gpg")
        assert item is not None
        self.assertEqual(item["status"], "limpo")
        self.assertTrue(item["tar_removido"])
        self.assertTrue(item["origem_removida"])
        self.assertGreater(item["espaco_liberado_bytes"], 0)

        # 4) Nova execução NÃO tenta limpar de novo nem consulta a API do Drive para item já limpo!
        calls_antes = len(fake_session.calls)
        rc_again = MODULO_04.run_cli(
            self._base_args() + ["--executar", "--sim"],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc_again, 0)
        self.assertEqual(len(fake_session.calls), calls_antes)

        # 5) --status exibe o registro sem erro
        rc_status = MODULO_04.run_cli(self._base_args() + ["--status"])
        self.assertEqual(rc_status, 0)

    def test_bloqueia_limpeza_se_arquivo_na_lixeira_ou_md5_divergente_no_drive(self) -> None:
        pasta_a, tar_a, _, md5_a = self._criar_enviado_pronto("Lixeira", drive_file_id="id_trash")
        pasta_b, tar_b, _, _md5_b = self._criar_enviado_pronto("Md5Errado", drive_file_id="id_bad_md5")

        fake_session = FakeVerifySession(
            {
                "id_trash": {
                    "id": "id_trash",
                    "name": "Lixeira.tar.gpg",
                    "trashed": True,
                    "size": str(tar_a.stat().st_size),
                    "md5Checksum": md5_a,
                },
                "id_bad_md5": {
                    "id": "id_bad_md5",
                    "name": "Md5Errado.tar.gpg",
                    "trashed": False,
                    "size": str(tar_b.stat().st_size),
                    "md5Checksum": "0" * 32,
                },
            }
        )

        rc = MODULO_04.run_cli(
            self._base_args() + ["--executar", "--sim"],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 1)
        # Nenhum arquivo local deve ter sido apagado!
        self.assertTrue(pasta_a.is_dir())
        self.assertTrue(tar_a.is_file())
        self.assertTrue(pasta_b.is_dir())
        self.assertTrue(tar_b.is_file())

    def test_recusa_apagar_symlink_ou_caminho_protegido(self) -> None:
        real_dir = self.animes_dir / "RealAnime"
        real_dir.mkdir()
        (real_dir / "ep01.mkv").write_bytes(b"dados")
        symlink_dir = self.animes_dir / "LinkPerigoso"
        symlink_dir.symlink_to(real_dir)

        tar_path = self.enviados_dir / "LinkPerigoso.tar.gpg"
        tar_path.write_bytes(b"tar")

        reg = UploadRegistry(self.registry_path)
        reg.registrar_envio(
            arquivo_tar="LinkPerigoso.tar.gpg",
            nome_pasta="LinkPerigoso",
            caminho_origem=str(symlink_dir),
            caminho_tar_local=str(tar_path),
            caminho_meta_local=None,
            tamanho_original_bytes=5,
            tamanho_tar_bytes=3,
            sha256_tar="abc",
            md5_tar=hashlib.md5(b"tar").hexdigest(),
            drive_file_id="id_link",
            drive_meta_file_id=None,
            pasta_remota="Animes/original",
        )

        rc = MODULO_04.run_cli(
            self._base_args() + ["--sem-verificar-drive", "--executar", "--sim"],
        )
        self.assertEqual(rc, 1)
        self.assertTrue(real_dir.is_dir())
        self.assertTrue(symlink_dir.is_symlink())
        self.assertTrue(tar_path.is_file())

    def test_limpeza_arquivo_unico_remove_arquivo_e_registra_espaco(self) -> None:
        filme_orig = self.animes_dir / "KimiNoNaWa.mkv"
        conteudo_orig = b"filme-unico-original-1234567890"
        filme_orig.write_bytes(conteudo_orig)

        tar_bytes = b"tar-filme-unico"
        tar_path = self.enviados_dir / "KimiNoNaWa.tar.gpg"
        tar_path.write_bytes(tar_bytes)
        md5_tar = hashlib.md5(tar_bytes).hexdigest()

        meta_path = self.enviados_dir / "KimiNoNaWa.meta.json"
        meta_path.write_text(
            json.dumps(
                {
                    "versao_schema": 1,
                    "tipo_origem": "arquivo",
                    "nome_pasta": "KimiNoNaWa",
                    "arquivo_criptografado": tar_path.name,
                    "caminho_origem": str(filme_orig),
                    "tamanho_original_bytes": len(conteudo_orig),
                    "tamanho_criptografado_bytes": len(tar_bytes),
                    "sha256_criptografado": hashlib.sha256(tar_bytes).hexdigest(),
                    "md5_criptografado": md5_tar,
                    "upload_gdrive": {
                        "drive_file_id": "drive_filme_1",
                        "pasta_remota": "Animes/original",
                        "md5_verificado": md5_tar,
                        "enviado_em": "2027-01-01T16:00:00-03:00",
                    },
                }
            ),
            encoding="utf-8",
        )

        fake_session = FakeVerifySession(
            {
                "drive_filme_1": {
                    "id": "drive_filme_1",
                    "name": "KimiNoNaWa.tar.gpg",
                    "trashed": False,
                    "size": str(len(tar_bytes)),
                    "md5Checksum": md5_tar,
                }
            }
        )

        rc = MODULO_04.run_cli(
            self._base_args() + ["--executar", "--sim"],
            client_factory=self._make_factory(fake_session),
        )
        self.assertEqual(rc, 0)
        self.assertFalse(filme_orig.exists())
        self.assertFalse(tar_path.exists())
        self.assertTrue((self.metas_arq_dir / "KimiNoNaWa.meta.json").is_file())

        reg = UploadRegistry(self.registry_path)
        item = reg.get("KimiNoNaWa.tar.gpg")
        assert item is not None
        self.assertEqual(item["status"], "limpo")
        self.assertTrue(item["origem_removida"])
        self.assertEqual(item["espaco_liberado_bytes"], len(conteudo_orig) + len(tar_bytes))


if __name__ == "__main__":
    unittest.main()
