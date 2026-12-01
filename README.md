# AureumVoter

Automação em Python com Playwright para executar a **Roleta Diária** e a **Votação** em múltiplas contas no AureumRO.

## Requisitos

- Python 3.10+
- Microsoft Edge, Google Chrome ou Chromium (Playwright)

## Instalação

```bash
pip install -r requirements.txt
```

Caso não tenha Edge nem Chrome instalados (ou queira usar o Chromium gerenciado pelo Playwright):

```bash
playwright install chromium
```

## Configuração

1. Copie `config.example.json` para `config.json`:

```bash
cp config.example.json config.json
```

2. Edite `config.json` com suas contas e preferências:

- `url_base`: URL do site (`https://aureumro.com`).
- `prefixo_usuario` + `total_numericas`: gera automaticamente `prefixo`, `prefixo1`, ..., `prefixoN`.
- `senha_padrao`: senha usada pelas contas geradas e por `contas_extras` sem senha individual. Pode ser sobrescrita pela variável de ambiente `AUREUM_SENHA`.
- `contas_extras`: lista de strings (`"usuario"`) ou objetos (`{"usuario": "...", "senha": "..."}`).
- `cooldown_votos_horas`: tempo de cooldown entre rodadas de votos (padrão: `11`).
- `votos_esperados`: quantidade mínima de cooldowns esperados na tela para confirmar a votação (padrão: `2`).
- `max_tentativas`: número máximo de rodadas de retentativa para contas com erro/parcial (padrão: `2`).
- `paralelo`: número de contas processadas simultaneamente (recomendado entre `1` e `3`).
- `headless`: `true` para rodar sem interface gráfica, `false` para modo visível.
- `navegador`: `auto` (tenta Edge -> Chrome -> Chromium), `msedge`, `chrome` ou `chromium`.
- `timeout_ms`: timeout padrão das ações no navegador em milissegundos (padrão: `15000`).
- `espera_confirmacao_voto_s`: espera adicional em segundos antes de validar os cooldowns (padrão: `8`).

## Uso

Execução padrão:

```bash
python bot_aureum.py
```

Consultar o status atual (roleta do dia e cooldown de votos) sem abrir o navegador:

```bash
python bot_aureum.py --status
```

### Opções de linha de comando

| Flag | Descrição |
| --- | --- |
| `--headless` / `--visivel` | Força modo invisível ou visível (sobrescreve `config.json`). |
| `--so-roleta` / `--so-votos` | Executa somente a roleta diária ou somente a votação. |
| `--conta USER [USER ...]` | Processa apenas as contas especificadas. |
| `--forcar` | Ignora o histórico/cooldown salvo em `status_contas.json`. |
| `--paralelo N` | Define quantas contas executar em paralelo. |
| `--tentativas N` | Define o máximo de tentativas em caso de falha. |
| `--navegador {auto,msedge,chrome,chromium}` | Escolhe o navegador utilizado. |
| `--status` | Exibe a tabela de status das contas e encerra. |
| `--config CAMINHO` | Usa um arquivo `config.json` alternativo. |
| `--sem-pausa` | Não aguarda `ENTER` ao finalizar (útil em agendamentos quando empacotado). |

## Arquivos gerados em execução

- `status_contas.json`: histórico salvo atomicamente com timestamps da roleta e dos votos por conta.
- `logs/bot_YYYY-MM-DD.log`: log diário detalhado da execução.
- `screenshots/`: capturas automáticas em caso de erro no login, roleta ou votação.