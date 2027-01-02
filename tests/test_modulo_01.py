"""Testes end-to-end e unitários do Módulo 01 (empacotar e criptografar)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.env import EnvError, get_passphrase, parse_env_file  # noqa: E402


def _load_module_01_main():
    main_path = REPO_ROOT / "01_empacotar_criptografar" / "main.py"
    spec = importlib.util.spec_from_file_location("modulo_01_main", main_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULO_01 = _load_module_01_main()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _md5_file(path: Path) -> str:
    hasher = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _decrypt_and_extract(gpg_file: Path, destino: Path, passphrase: str) -> subprocess.CompletedProcess[bytes]:
    """Descriptografa um .tar.gpg e extrai via tar em streaming para validar round-trip."""
    destino.mkdir(parents=True, exist_ok=True)
    gpg_proc = subprocess.Popen(
        [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--passphrase-fd",
            "0",
            "--decrypt",
            str(gpg_file),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    tar_proc = subprocess.Popen(
        ["tar", "-xf", "-", "-C", str(destino)],
        stdin=gpg_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert gpg_proc.stdout is not None
    gpg_proc.stdout.close()

    assert gpg_proc.stdin is not None
    gpg_proc.stdin.write(passphrase.encode("utf-8") + b"\n")
    gpg_proc.stdin.close()

    tar_out, tar_err = tar_proc.communicate()
    if gpg_proc.stderr is not None:
        gpg_err = gpg_proc.stderr.read()
        gpg_proc.stderr.close()
    else:
        gpg_err = b""
    gpg_rc = gpg_proc.wait()

    returncode = gpg_rc if gpg_rc != 0 else tar_proc.returncode
    return subprocess.CompletedProcess(
        args=["gpg | tar"],
        returncode=returncode,
        stdout=tar_out,
        stderr=gpg_err + tar_err,
    )


class TestEnvUtils(unittest.TestCase):
    def test_parse_env_file_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# comentário",
                        "ANIME_CRYPTO_PASSPHRASE='senha-do-arquivo'",
                        'export OUTRA="valor com espaço"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            parsed = parse_env_file(env_file)
            self.assertEqual(parsed["ANIME_CRYPTO_PASSPHRASE"], "senha-do-arquivo")
            self.assertEqual(parsed["OUTRA"], "valor com espaço")

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANIME_CRYPTO_PASSPHRASE", None)
                self.assertEqual(
                    get_passphrase(env_file=env_file),
                    "senha-do-arquivo",
                )

            with mock.patch.dict(os.environ, {"ANIME_CRYPTO_PASSPHRASE": "senha-do-env"}):
                self.assertEqual(
                    get_passphrase(env_file=env_file),
                    "senha-do-env",
                )

    def test_missing_passphrase_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANIME_CRYPTO_PASSPHRASE", None)
                with self.assertRaises(EnvError):
                    get_passphrase(env_file=Path(tmp) / "nao_existe.env")


class TestModulo01Pipeline(unittest.TestCase):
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

        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.config_path = self.config_dir / "pastas.json"
        self.output_dir = self.root / "pronto_para_proxima_etapa"
        self.env_file = self.root / ".env"
        self.passphrase = "SenhaSuperSecreta#2026!"
        self.env_file.write_text(
            f'ANIME_CRYPTO_PASSPHRASE="{self.passphrase}"\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _criar_anime(self, rel_path: str, arquivos: dict[str, bytes]) -> Path:
        pasta = self.root / "animes" / rel_path
        pasta.mkdir(parents=True, exist_ok=True)
        for nome_rel, conteudo in arquivos.items():
            alvo = pasta / nome_rel
            alvo.parent.mkdir(parents=True, exist_ok=True)
            alvo.write_bytes(conteudo)
        return pasta

    def _escrever_config(self, pastas: list[Path]) -> None:
        data = {
            "pasta_saida": str(self.output_dir),
            "pastas": [str(p) for p in pastas],
        }
        self.config_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def test_roundtrip_completo_e_arquivamento_automatico_json(self) -> None:
        conteudo_ep1 = os.urandom(256 * 1024)
        conteudo_sub = "1\n00:00:01,000 --> 00:00:03,000\nOlá mundo!\n".encode("utf-8")
        anime = self._criar_anime(
            "Frieren - Além da Jornada",
            {
                "Episódio 01 [1080p].mkv": conteudo_ep1,
                "legendas/pt-BR.srt": conteudo_sub,
            },
        )
        self._escrever_config([anime])

        rc = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
            ]
        )
        self.assertEqual(rc, 0)

        # Verifica arquivos gerados e limpeza de staging
        gpg_file = self.output_dir / "Frieren - Além da Jornada.tar.gpg"
        meta_file = self.output_dir / "Frieren - Além da Jornada.meta.json"
        self.assertTrue(gpg_file.is_file())
        self.assertTrue(meta_file.is_file())
        self.assertFalse((self.output_dir / ".em_andamento").exists())

        # Verifica metadados e SHA-256
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["caminho_origem"], str(anime.resolve()))
        self.assertEqual(meta["nome_pasta"], "Frieren - Além da Jornada")
        self.assertEqual(meta["total_arquivos"], 2)
        self.assertEqual(meta["tamanho_original_bytes"], len(conteudo_ep1) + len(conteudo_sub))
        self.assertEqual(meta["tamanho_criptografado_bytes"], gpg_file.stat().st_size)
        self.assertEqual(meta["sha256_criptografado"], _sha256_file(gpg_file))
        self.assertEqual(meta["md5_criptografado"], _md5_file(gpg_file))

        # Verifica pasta original intacta
        self.assertEqual((anime / "Episódio 01 [1080p].mkv").read_bytes(), conteudo_ep1)

        # Verifica falha com senha errada
        bad_extract = self.root / "extracao_errada"
        bad_res = _decrypt_and_extract(gpg_file, bad_extract, "senha-errada")
        self.assertNotEqual(bad_res.returncode, 0)

        # Verifica descriptografia e extração perfeitas com a senha correta
        extract_dir = self.root / "extracao_ok"
        ok_res = _decrypt_and_extract(gpg_file, extract_dir, self.passphrase)
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr.decode("utf-8", errors="replace"))
        restaurada = extract_dir / "Frieren - Além da Jornada"
        self.assertEqual((restaurada / "Episódio 01 [1080p].mkv").read_bytes(), conteudo_ep1)
        self.assertEqual((restaurada / "legendas/pt-BR.srt").read_bytes(), conteudo_sub)

        # Verifica rotação automática do JSON
        historico_files = list((self.config_dir / "historico").glob("pastas_*.json"))
        self.assertEqual(len(historico_files), 1)
        arquivado = json.loads(historico_files[0].read_text(encoding="utf-8"))
        self.assertEqual(arquivado["pastas"], [str(anime)])

        novo_config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(novo_config["pastas"], [])
        self.assertEqual(novo_config["pasta_saida"], str(self.output_dir))

    def test_idempotencia_e_force_e_manter_json(self) -> None:
        anime = self._criar_anime("Monster", {"ep01.mkv": b"conteudo-v1"})
        self._escrever_config([anime])

        # Primeira execução com --manter-json
        rc1 = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
                "--manter-json",
            ]
        )
        self.assertEqual(rc1, 0)
        self.assertFalse((self.config_dir / "historico").exists())
        self.assertEqual(
            json.loads(self.config_path.read_text(encoding="utf-8"))["pastas"],
            [str(anime)],
        )

        gpg_file = self.output_dir / "Monster.tar.gpg"
        meta_file = self.output_dir / "Monster.meta.json"
        sha_inicial = json.loads(meta_file.read_text(encoding="utf-8"))["sha256_criptografado"]

        # Altera conteúdo e reexecuta SEM --force -> deve pular
        (anime / "ep01.mkv").write_bytes(b"conteudo-v2-alterado")
        rc2 = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
                "--manter-json",
            ]
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(
            json.loads(meta_file.read_text(encoding="utf-8"))["sha256_criptografado"],
            sha_inicial,
        )

        # Reexecuta COM --force -> deve reempacotar e atualizar
        rc3 = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
                "--force",
                "--manter-json",
            ]
        )
        self.assertEqual(rc3, 0)
        novo_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertNotEqual(novo_meta["sha256_criptografado"], sha_inicial)
        self.assertEqual(novo_meta["sha256_criptografado"], _sha256_file(gpg_file))

    def test_desambiguacao_colisao_mesmo_nome_e_entre_execucoes(self) -> None:
        pasta_a = self._criar_anime("AnimeA/Temporada 1", {"ep01.mkv": b"A1"})
        pasta_b = self._criar_anime("AnimeB/Temporada 1", {"ep01.mkv": b"B1"})

        # Execução 1: só pasta_a -> gera Temporada 1.tar.gpg
        self._escrever_config([pasta_a])
        self.assertEqual(
            MODULO_01.run_cli(["--config", str(self.config_path), "--env", str(self.env_file)]),
            0,
        )
        self.assertTrue((self.output_dir / "Temporada 1.tar.gpg").is_file())

        # Execução 2: só pasta_b -> colide com Temporada 1 existente -> desambigua com hash
        self._escrever_config([pasta_b])
        self.assertEqual(
            MODULO_01.run_cli(["--config", str(self.config_path), "--env", str(self.env_file)]),
            0,
        )
        gpg_files = sorted(p.name for p in self.output_dir.glob("*.tar.gpg"))
        self.assertEqual(len(gpg_files), 2)
        self.assertIn("Temporada 1.tar.gpg", gpg_files)
        desambiguado = [n for n in gpg_files if n.startswith("Temporada 1__")][0]
        self.assertTrue(desambiguado.endswith(".tar.gpg"))

        # Execução 3: repetir pasta_b -> deve reconhecer pela origem no .meta.json e pular
        self._escrever_config([pasta_b])
        self.assertEqual(
            MODULO_01.run_cli(
                [
                    "--config",
                    str(self.config_path),
                    "--env",
                    str(self.env_file),
                    "--manter-json",
                ]
            ),
            0,
        )
        self.assertEqual(len(list(self.output_dir.glob("*.tar.gpg"))), 2)

    def test_erro_parcial_continua_lote_e_preserva_json(self) -> None:
        anime_ok = self._criar_anime("Cowboy Bebop", {"ep01.mkv": b"jazz"})
        inexistente = self.root / "animes" / "NaoExiste"
        self._escrever_config([inexistente, anime_ok])

        rc = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
            ]
        )
        self.assertEqual(rc, 1)
        self.assertTrue((self.output_dir / "Cowboy Bebop.tar.gpg").is_file())
        # Como houve erro, o JSON NÃO deve ser arquivado nem limpo
        self.assertFalse((self.config_dir / "historico").exists())
        self.assertEqual(
            len(json.loads(self.config_path.read_text(encoding="utf-8"))["pastas"]),
            2,
        )

    def test_dry_run_nao_escreve_nada_nem_exige_senha(self) -> None:
        anime = self._criar_anime("Steins;Gate", {"ep01.mkv": b"el psy kongroo"})
        self._escrever_config([anime])

        rc = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.root / "inexistente.env"),
                "--dry-run",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(self.output_dir.exists())
        self.assertFalse((self.config_dir / "historico").exists())
        self.assertEqual(
            json.loads(self.config_path.read_text(encoding="utf-8"))["pastas"],
            [str(anime)],
        )

    def test_lista_vazia_nao_cria_historico(self) -> None:
        self._escrever_config([])
        rc = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.config_dir / "historico").exists())

    def test_arquivo_unico_roundtrip_desambiguacao_e_idempotencia(self) -> None:
        filmes_dir = self.root / "filmes"
        filmes_dir.mkdir(parents=True)
        conteudo_mkv = os.urandom(128 * 1024)
        filme_mkv = filmes_dir / "Kimi no Na wa [BD 1080p].mkv"
        filme_mkv.write_bytes(conteudo_mkv)

        # 1) Empacota arquivo único: usa o stem no .tar.gpg e preserva o arquivo na raiz do .tar
        self._escrever_config([filme_mkv])
        rc = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
                "--manter-json",
            ]
        )
        self.assertEqual(rc, 0)

        gpg_file = self.output_dir / "Kimi no Na wa [BD 1080p].tar.gpg"
        meta_file = self.output_dir / "Kimi no Na wa [BD 1080p].meta.json"
        self.assertTrue(gpg_file.is_file())
        self.assertTrue(meta_file.is_file())

        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["tipo_origem"], "arquivo")
        self.assertEqual(meta["nome_pasta"], "Kimi no Na wa [BD 1080p]")
        self.assertEqual(meta["caminho_origem"], str(filme_mkv.resolve()))
        self.assertEqual(meta["total_arquivos"], 1)
        self.assertEqual(meta["tamanho_original_bytes"], len(conteudo_mkv))
        self.assertEqual(meta["sha256_criptografado"], _sha256_file(gpg_file))
        self.assertEqual(meta["md5_criptografado"], _md5_file(gpg_file))

        # Roundtrip de descriptografia + extração
        extract_dir = self.root / "extracao_arquivo_unico"
        res = _decrypt_and_extract(gpg_file, extract_dir, self.passphrase)
        self.assertEqual(res.returncode, 0, msg=res.stderr.decode("utf-8", errors="replace"))
        self.assertEqual((extract_dir / "Kimi no Na wa [BD 1080p].mkv").read_bytes(), conteudo_mkv)

        # 2) Idempotência: repetir o mesmo arquivo único pula sem reempacotar
        sha_antes = meta["sha256_criptografado"]
        filme_mkv.write_bytes(b"alterado-depois")
        rc_skip = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
                "--manter-json",
            ]
        )
        self.assertEqual(rc_skip, 0)
        self.assertEqual(
            json.loads(meta_file.read_text(encoding="utf-8"))["sha256_criptografado"],
            sha_antes,
        )

        # 3) Colisão de stem entre dois arquivos (Filme.mkv e Filme.mp4) no mesmo lote desambigua
        arq_mkv = filmes_dir / "FilmeColisao.mkv"
        arq_mp4 = filmes_dir / "FilmeColisao.mp4"
        arq_mkv.write_bytes(b"video-mkv")
        arq_mp4.write_bytes(b"video-mp4")
        self._escrever_config([arq_mkv, arq_mp4])
        rc_col = MODULO_01.run_cli(
            [
                "--config",
                str(self.config_path),
                "--env",
                str(self.env_file),
            ]
        )
        self.assertEqual(rc_col, 0)
        colisao_tars = sorted(p.name for p in self.output_dir.glob("FilmeColisao*.tar.gpg"))
        self.assertEqual(len(colisao_tars), 2)
        self.assertTrue(all("__ " not in name and "__" in name for name in colisao_tars))


if __name__ == "__main__":
    unittest.main()
