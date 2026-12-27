# Módulo 02 — Upload para Google Drive (`Animes/original`)

Envia os arquivos `.tar.gpg` (e `.meta.json`) gerados pelo Módulo 01 em `02_upload_google_drive/entrada/` para a pasta **`Animes/original`** na raiz ("Meu Drive") do Google Drive, utilizando o mesmo mecanismo de OAuth 2.0 + upload resumível em blocos (8 MB por padrão) com validação MD5 do projeto `pessoal_backup-disco-servidor`.

## O que o Módulo 02 faz

1. Garante na raiz do Google Drive (`'root'`) a pasta **`Animes`** e, dentro dela, a subpasta **`original`** (criando automaticamente se ainda não existirem).
2. Verifica a cota disponível na conta do Google Drive antes de enviar cada arquivo.
3. Envia cada `<nome>.tar.gpg` por **upload resumível em blocos** (`UPLOAD_CHUNK_MB=8`), salvando a URI da sessão em `02_upload_google_drive/state/sessions.json` para retomar do byte exato caso a internet caia ou o processo seja interrompido.
4. Valida **tamanho + MD5** retornados pelo Google Drive contra o arquivo local (reaproveitando o `md5_criptografado` já gravado pelo Módulo 01, sem precisar reler dezenas de GB do disco).
5. Se o arquivo já existir íntegro em `Animes/original` (mesmo nome, tamanho e MD5), pula o reenvio automaticamente.
6. Atualiza o `<nome>.meta.json` com o bloco `upload_gdrive` (`drive_file_id`, `pasta_remota`, `md5_verificado`, `enviado_em`), envia o `.meta.json` para `Animes/original`, move ambos para **`02_upload_google_drive/enviados/`** e registra o envio em **`registro/historico_envios.json`** (usado pelo Módulo 04).

## Configuração (uma única vez)

1. Instale as dependências em um ambiente virtual na raiz do repositório:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. Preencha `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` no `.env` (você pode usar exatamente os mesmos do `/home/julio/pessoal_backup-disco-servidor/.env`).

3. Autorize o acesso ao Google Drive (salva `02_upload_google_drive/state/token.json` com permissão `600`):
   ```bash
   python3 02_upload_google_drive/main.py auth
   ```
   *(Se estiver sem interface gráfica, use `--no-browser` para copiar a URL manualmente.)*

## Uso

```bash
# Ver fila pendente em entrada/ e espaço livre no Google Drive
python3 02_upload_google_drive/main.py status

# Simular envio sem conectar ao Drive nem mover arquivos
python3 02_upload_google_drive/main.py upload --dry-run

# Enviar todos os arquivos pendentes para Animes/original
python3 02_upload_google_drive/main.py upload
```

### Opções úteis do `upload`

| Opção | Descrição |
| --- | --- |
| `--entrada CAMINHO` | Pasta de origem com os `.tar.gpg` (padrão: `02_upload_google_drive/entrada`) |
| `--enviados CAMINHO` | Pasta local de destino após confirmar o upload (padrão: `02_upload_google_drive/enviados`) |
| `--registro CAMINHO` | Caminho do registro permanente de envios (padrão: `registro/historico_envios.json`) |
| `--sem-meta` | Envia apenas o `.tar.gpg` (não sobe o `.meta.json` para o Drive) |
| `--dry-run` | Simula sem enviar nem mover arquivos |
| `--verbose` | Logs detalhados |
