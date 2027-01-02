# Módulo 01 — Empacotar e Criptografar

Lê um arquivo JSON com caminhos de **pastas ou arquivos únicos** de animes (ex.: filmes `.mkv` soltos), empacota cada item em `.tar` puro (sem compressão) em streaming direto para `gpg` simétrico (`AES-256`, compressão interna desligada `-z 0`), calcula SHA-256 e MD5 em passagem única e grava atomicamente na pasta de entrada do Módulo 02 (`02_upload_google_drive/entrada` por padrão).

## Formato do JSON (`config/pastas.json`)

```json
{
  "pasta_saida": "02_upload_google_drive/entrada",
  "pastas": [
    "/mnt/hd/animes/Frieren",
    "/mnt/hd/animes/Monster",
    "/mnt/hd/filmes/Kimi no Na wa [BD 1080p].mkv"
  ]
}
```

- `pasta_saida` *(opcional)*: caminho absoluto ou relativo à raiz do repositório. Se omitido ou vazio, usa `02_upload_google_drive/entrada`.
- `pastas`: lista direta de caminhos de pastas **ou arquivos únicos**. Cada caminho gera 1 arquivo `.tar.gpg` + 1 arquivo `.meta.json` (para arquivos únicos, o nome do `.tar.gpg` usa o nome sem extensão, ex.: `Kimi no Na wa [BD 1080p].tar.gpg`).

## Arquivos Gerados na Saída

Para cada pasta empacotada com sucesso são gravados (de forma atômica via `.em_andamento/`):

- `<nome>.tar.gpg` — arquivo `.tar` puro criptografado com GPG AES-256.
- `<nome>.meta.json` — metadados contendo `caminho_origem`, `nome_pasta`, `tamanho_original_bytes`, `total_arquivos`, `tamanho_criptografado_bytes`, `sha256_criptografado`, `md5_criptografado`, `algoritmo_criptografia` e `criado_em`.

Se duas pastas de caminhos diferentes tiverem o mesmo nome final (ex.: `AnimeA/S01` e `AnimeB/S01`), o módulo desambigua automaticamente usando um sufixo curto baseado no hash do caminho (`S01__<hash8>`).

## Rotação Automática do JSON

Quando **100% das pastas** do lote terminam sem falhas (e fora do modo `--dry-run`):

1. Uma cópia exata do JSON processado é salva em `config/historico/pastas_YYYY-MM-DD_HH-MM-SS.json`.
2. O arquivo `config/pastas.json` é recriado preservando `pasta_saida` e com `"pastas": []`.

Se houver qualquer erro em um item, o JSON **não** é alterado para que você possa corrigir e rodar novamente (pastas já prontas serão puladas automaticamente).

## Opções da CLI

```bash
python3 01_empacotar_criptografar/main.py [opções]
```

| Opção | Descrição |
| --- | --- |
| `--config CAMINHO` | Caminho do JSON de entrada (padrão: `config/pastas.json`) |
| `--env CAMINHO` | Caminho do arquivo `.env` (padrão: `.env`) |
| `--env-var NOME` | Nome da variável de ambiente com a senha (padrão: `ANIME_CRYPTO_PASSPHRASE`) |
| `--force` | Reempacota e sobrescreve pastas já existentes na saída |
| `--dry-run` | Simula sem gravar arquivos nem arquivar o JSON |
| `--manter-json` | Não arquiva nem zera o JSON de entrada ao finalizar com sucesso |
| `--verbose` | Exibe logs detalhados (`DEBUG`) |

## Como Descriptografar e Extrair (Ambiente Remoto / Validação)

1. Validar integridade (compare com `sha256_criptografado` do `.meta.json`):
   ```bash
   sha256sum "Frieren.tar.gpg"
   ```

2. Descriptografar e extrair em streaming direto (sem gerar `.tar` intermediário):
   ```bash
   printf '%s\n' "$ANIME_CRYPTO_PASSPHRASE" | \
     gpg --batch --pinentry-mode loopback --no-symkey-cache --passphrase-fd 0 --decrypt "Frieren.tar.gpg" | \
     tar -xf - -C /destino/extracao
   ```
