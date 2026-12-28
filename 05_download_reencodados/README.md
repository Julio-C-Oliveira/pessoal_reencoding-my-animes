# Módulo 05 — Download de Animes Reencodados (`Animes/reencodados`)

Consulta os pacotes `.tar.gpg` disponíveis em **`Animes/reencodados`** no Google Drive, pergunta ao usuário qual anime deseja baixar e se quer baixar **somente um episódio**, **todos os episódios** ou **comparar um episódio (original + reencodado)**, descriptografando em **streaming direto** (`Google Drive → gpg --decrypt → extração`) para `05_download_reencodados/animes_baixados/` sem gravar o `.tar.gpg` intermediário no disco.

## Como funciona

1. **Lista de animes reencodados**: consulta `Animes/reencodados` no Google Drive (reaproveitando o token OAuth `02_upload_google_drive/state/token.json` do Módulo 02) e exibe todos os `.tar.gpg` disponíveis com seus tamanhos.
2. **Lista prévia de episódios via `.meta.json`**: após selecionar o anime, baixa apenas o `<Anime>.meta.json` (alguns KB) para listar os episódios disponíveis (com tamanho, codec, CRF e VMAF) antes de baixar qualquer vídeo.
3. **Download em streaming direto**:
   - **Somente 1 episódio**: faz streaming do `.tar.gpg` com retomada automática via HTTP `Range` em caso de oscilação de rede, extrai apenas o episódio escolhido (validando o tamanho exato) e **interrompe o download imediatamente** após a extração para economizar banda e tempo. Se o episódio já existir localmente com o mesmo tamanho, pula o download automaticamente.
   - **Comparar 1 episódio (Original + Reencodado)**: baixa em streaming (com parada antecipada) o episódio correspondente de **`Animes/original`** e o de **`Animes/reencodados`** lado a lado em `05_download_reencodados/animes_baixados/<Anime>/comparacao/` com sufixos `__ORIGINAL` e `__REENCODADO` (respeitando inclusive mudança de extensão, ex.: `.mp4` → `.mkv`), exibindo um resumo comparativo de tamanho, economia, codec, CRF e VMAF.
   - **Todos os episódios**: faz streaming completo extraindo todos os episódios e arquivos auxiliares para `05_download_reencodados/animes_baixados/<Anime>/`, validando integridade completa ao final (**GPG MDC + tamanho + MD5 do Google Drive + SHA-256 do `.meta.json`**).
4. **Segurança**: grava arquivos atomicamente (`.tmp` → `os.replace`) e bloqueia qualquer tentativa de *path traversal* no stream `.tar`.

## Uso interativo (padrão)

```bash
python3 05_download_reencodados/main.py
```

O menu interativo guia em 2 ou 3 passos:
1. Escolher o anime reencodado da lista.
2. Escolher `[1] Todos os episódios`, `[2] Somente um episódio (reencodado)` ou `[3] Comparar um episódio (original + reencodado)`.
3. (Se escolheu 1 episódio ou comparação) Escolher qual episódio da lista baixar.

Os arquivos prontos para assistir são salvos em:
```text
05_download_reencodados/animes_baixados/<Nome do Anime>/
05_download_reencodados/animes_baixados/<Nome do Anime>/comparacao/   # no modo comparação (__ORIGINAL e __REENCODADO)
```

## Uso direto por flags (não-interativo)

```bash
# Apenas listar animes disponíveis em Animes/reencodados
python3 05_download_reencodados/main.py --listar

# Baixar todos os episódios de um anime específico
python3 05_download_reencodados/main.py --anime "Frieren" --todos

# Baixar apenas o episódio 1 (pelo número na lista ou nome do arquivo)
python3 05_download_reencodados/main.py --anime "Frieren" --episodio 1
python3 05_download_reencodados/main.py --anime "Frieren" --episodio "ep01.mkv"

# Modo comparação: baixar original + reencodado do episódio 1 lado a lado
python3 05_download_reencodados/main.py --anime "Frieren" --comparar 1
```

### Opções da CLI

| Opção | Descrição |
| --- | --- |
| `--listar` | Apenas lista os animes reencodados em `Animes/reencodados` e sai |
| `--anime NOME` | Seleciona o anime diretamente pelo nome (ou número na lista) |
| `--todos` | Baixa todos os episódios e arquivos auxiliares |
| `--episodio EP` | Baixa somente o episódio informado (número 1-based, caminho relativo ou nome) |
| `--comparar EP` | Baixa o episódio original (`Animes/original`) e o reencodado (`Animes/reencodados`) lado a lado em `comparacao/` |
| `--destino CAMINHO` | Pasta de destino local (padrão: `05_download_reencodados/animes_baixados`) |
| `--pasta-remota CAMINHO` | Pasta de reencodados no Drive separada por `/` (padrão: `Animes/reencodados`) |
| `--pasta-original CAMINHO` | Pasta de originais no Drive para comparação (padrão: `Animes/original`) |
| `--force` | Sobrescreve arquivos já existentes na pasta de destino |
| `--env CAMINHO` | Caminho do `.env` (padrão: `.env`) |
| `--env-var NOME` | Nome da variável de senha GPG (padrão: `ANIME_CRYPTO_PASSPHRASE`) |
| `--state-dir CAMINHO` | Pasta do `token.json` do Módulo 02 (padrão: `02_upload_google_drive/state`) |
| `--verbose` | Exibe logs detalhados (`DEBUG`) |
