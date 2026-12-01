# AureumVoter

Automação em Python com Playwright para executar a **Roleta Diária** e a **Votação** em múltiplas contas no AureumRO, com **Painel Web Local** para gerenciar contas e configurar o agendamento automático de **12h em 12h**.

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

## Painel Web Local (Interface)

Para abrir a interface visual no navegador:

```bash
python bot_aureum.py --ui
```

> **No executável Windows (`AureumVoter.exe`)**: dar clique duplo sem argumentos abre automaticamente o painel web; já o agendamento automático roda silenciosamente com `--headless --sem-pausa` e fecha ao terminar.

Pelo painel você pode:
- **Gerenciar contas**: adicionar conta individual ou em lote (`prefixo` + intervalo), editar senha, pausar/reativar ou excluir qualquer conta (mesmo contas criadas originalmente por `prefixo_usuario`).
- **Configurar o agendamento de 12h em 12h**: ativar, alterar o horário inicial (ex.: `08:00` e `20:00`) ou desativar a tarefa `AureumVoter_12h` direto no Agendador de Tarefas do Windows (`schtasks`), ou copiar a linha de `cron` pronta no Linux/macOS.
- **Executar manualmente**: disparar todas as contas ou apenas as selecionadas acompanhando o log ao vivo e visualizando screenshots de erro.
- **Editar configurações**: ajustar navegador, paralelismo, cooldown, fuso horário, retenção de arquivos e webhook do Discord sem editar JSON manualmente.

## Configuração manual (`config.json`)

1. Copie `config.example.json` para `config.json` (ou deixe o painel criar automaticamente):

```bash
cp config.example.json config.json
```

2. Principais opções:

- `url_base`: URL do site (`https://aureumro.com`).
- `prefixo_usuario` + `total_numericas`: gera automaticamente `prefixo`, `prefixo1`, ..., `prefixoN`.
- `senha_padrao`: senha usada pelas contas sem senha individual. Pode ser sobrescrita pela variável de ambiente `AUREUM_SENHA`.
- `contas_extras`: lista de strings (`"usuario"`) ou objetos (`{"usuario": "...", "senha": "..."}`).
- `contas_pausadas`: lista de usuários temporariamente pausados (ignorados nas execuções automáticas).
- `cooldown_votos_horas`: tempo de cooldown entre rodadas de votos (padrão: `11`).
- `votos_esperados`: quantidade mínima de cooldowns esperados na tela para confirmar a votação (padrão: `2`).
- `max_tentativas`: número máximo de rodadas de retentativa para contas com erro/parcial (padrão: `2`).
- `paralelo`: número de contas processadas simultaneamente (recomendado entre `1` e `3`).
- `headless`: `true` para rodar sem interface gráfica, `false` para modo visível.
- `otimizar_headless`: quando `true` em modo headless, bloqueia imagens, fontes e mídia para economizar RAM e banda (padrão: `true`).
- `navegador`: `auto` (tenta Edge -> Chrome -> Chromium), `msedge`, `chrome` ou `chromium`.
- `timeout_ms`: timeout padrão das ações no navegador em milissegundos (padrão: `15000`).
- `timeout_confirmacao_voto_s`: tempo máximo em segundos aguardando todos os votos exibirem `AGUARDANDO COOLDOWN` antes de fechar a conta (padrão: `60`).
- `espera_confirmacao_voto_s`: pausa final em segundos após os cooldowns aparecerem na tela (padrão: `4`).
- `intervalo_entre_contas_s`: pausa em segundos entre contas consecutivas para evitar limite de tentativas no login (padrão: `8`).
- `espera_rate_limit_s`: espera em segundos quando o site exibir `Muitas tentativas. Aguarda 1 minuto.` (padrão: `65`).
- `timezone`: fuso horário IANA para cálculo da roleta diária e cooldowns (ex.: `America/Sao_Paulo`; vazio usa o horário local).
- `retencao_dias`: remove automaticamente logs e screenshots mais antigos que X dias (`0` desativa; padrão: `14`).
- `webhook_discord`: URL de webhook do Discord para envio do resumo final (também aceita a variável de ambiente `AUREUM_WEBHOOK_DISCORD`).
- `notificar_apenas_erros`: quando `true`, só envia notificação ao Discord se houver `ERRO` ou `PARCIAL`.

## Uso por linha de comando (CLI)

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
| `--ui` | Abre o painel web local no navegador. |
| `--porta N` | Define a porta local do painel web (padrão: `8765`). |
| `--no-browser` | Inicia o painel web sem abrir automaticamente o navegador. |
| `--headless` / `--visivel` | Força modo invisível ou visível (sobrescreve `config.json`). |
| `--so-roleta` / `--so-votos` | Executa somente a roleta diária ou somente a votação. |
| `--conta USER [USER ...]` | Processa apenas as contas especificadas. |
| `--forcar` | Ignora o histórico/cooldown salvo em `status_contas.json`. |
| `--paralelo N` | Define quantas contas executar em paralelo. |
| `--tentativas N` | Define o máximo de tentativas em caso de falha. |
| `--navegador {auto,msedge,chrome,chromium}` | Escolhe o navegador utilizado. |
| `--status` | Exibe a tabela de status das contas e encerra. |
| `--config CAMINHO` | Usa um arquivo `config.json` alternativo. |
| `--status-file CAMINHO` | Usa um arquivo `status_contas.json` alternativo. |
| `--loop` | Mantém o bot em execução aguardando o próximo cooldown ou reset diário. |
| `--intervalo-min N` | Define intervalo fixo em minutos entre ciclos quando usado com `--loop`. |
| `--sem-pausa` | Não aguarda `ENTER` ao finalizar (útil em agendamentos). |

## Testes

```bash
python -m unittest discover -s tests -v
```

## Build Windows (.exe)

O workflow [.github/workflows/release.yml](.github/workflows/release.yml) gera `AureumVoter.exe` (já com o painel web embutido) via PyInstaller sob demanda (`Actions -> Build Windows Executable -> Run workflow`) ou automaticamente ao publicar uma tag `v*` (ex.: `v1.0.0`).

## Arquivos gerados em execução

- `status_contas.json`: histórico salvo atomicamente com timestamps da roleta e dos votos por conta.
- `logs/bot_YYYY-MM-DD.log`: log diário detalhado da execução.
- `screenshots/`: capturas automáticas em caso de erro no login, roleta ou votação.