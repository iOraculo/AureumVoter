from __future__ import annotations

import argparse
import asyncio
import json
import logging
import mimetypes
import os
import platform
import queue
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
from collections import deque
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import bot_aureum as bot

NOME_TAREFA_WINDOWS = "AureumVoter_12h"
PADRAO_HORA = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
CAMPOS_CONFIG_EDITAVEIS = (
    "url_base",
    "cooldown_votos_horas",
    "votos_esperados",
    "max_tentativas",
    "paralelo",
    "headless",
    "otimizar_headless",
    "navegador",
    "timeout_ms",
    "timeout_confirmacao_voto_s",
    "espera_confirmacao_voto_s",
    "espera_max_cooldown_curto_s",
    "intervalo_entre_contas_s",
    "espera_rate_limit_s",
    "timezone",
    "retencao_dias",
    "notificar_apenas_erros",
)


def resolver_dir_ui() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidato = Path(meipass) / "ui"
        if candidato.exists():
            return candidato
    return Path(__file__).resolve().parent / "ui"


def _partes_comando_agendamento(
    config_path: Path, status_path: Path
) -> tuple[str, str, str]:
    args_comuns = f'--headless --sem-pausa --config "{config_path}"'
    if status_path != bot.DEFAULT_STATUS_PATH:
        args_comuns += f' --status-file "{status_path}"'

    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return str(exe_path), args_comuns, str(exe_path.parent)

    python_exe = Path(sys.executable).resolve()
    if platform.system() == "Windows":
        pythonw = python_exe.with_name("pythonw.exe")
        if pythonw.exists():
            python_exe = pythonw
    script_path = Path(bot.__file__).resolve()
    return str(python_exe), f'"{script_path}" {args_comuns}', str(script_path.parent)


def _comando_agendamento(config_path: Path, status_path: Path) -> str:
    exe, args, _ = _partes_comando_agendamento(config_path, status_path)
    return f'"{exe}" {args}'


def _calcular_horarios_12h(hora_inicial: str) -> tuple[str, str]:
    match = PADRAO_HORA.match(hora_inicial.strip())
    if not match:
        raise ValueError("Horário inválido. Use o formato HH:MM (ex.: 08:00).")
    hora = int(match.group(1))
    minuto = int(match.group(2))
    segunda_hora = (hora + 12) % 24
    return f"{hora:02d}:{minuto:02d}", f"{segunda_hora:02d}:{minuto:02d}"


def _cron_exemplo_12h(hora_inicial: str, config_path: Path, status_path: Path) -> str:
    h1, h2 = _calcular_horarios_12h(hora_inicial)
    hh1, mm = h1.split(":")
    hh2, _ = h2.split(":")
    cmd = _comando_agendamento(config_path, status_path)
    return f"{int(mm)} {int(hh1)},{int(hh2)} * * * {cmd}"


def _decodificar_saida(dados: bytes | str | None) -> str:
    if dados is None:
        return ""
    if isinstance(dados, str):
        return dados
    for enc in ("utf-8", "cp850", "cp1252"):
        try:
            return dados.decode(enc)
        except UnicodeDecodeError:
            continue
    return dados.decode("utf-8", errors="replace")


def _rodar_schtasks(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": timeout,
        "check": False,
    }
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kwargs["creationflags"] = create_no_window
    proc = subprocess.run(["schtasks", *args], **kwargs)
    return (
        proc.returncode,
        _decodificar_saida(proc.stdout),
        _decodificar_saida(proc.stderr),
    )


def _proximo_start_boundary(horario_hhmm: str, agora: datetime) -> str:
    hh, mm = (int(p) for p in horario_hhmm.split(":"))
    candidato = agora.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidato <= agora:
        candidato += timedelta(days=1)
    return candidato.strftime("%Y-%m-%dT%H:%M:00")


def _gerar_xml_tarefa_12h(
    hora_inicial: str,
    config_path: Path,
    status_path: Path,
    agora: datetime | None = None,
) -> str:
    h1, h2 = _calcular_horarios_12h(hora_inicial)
    exe, args, workdir = _partes_comando_agendamento(config_path, status_path)
    ref = agora or datetime.now()
    inicio_1 = _proximo_start_boundary(h1, ref)
    inicio_2 = _proximo_start_boundary(h2, ref)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Executa o AureumVoter automaticamente duas vezes ao dia ({h1} e {h2}).</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{inicio_1}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
    <CalendarTrigger>
      <StartBoundary>{inicio_2}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(exe)}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
      <WorkingDirectory>{xml_escape(workdir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def consultar_agendamento(
    config_path: Path, status_path: Path, hora_padrao: str = "08:00"
) -> dict[str, Any]:
    sistema = platform.system()
    comando = _comando_agendamento(config_path, status_path)
    h1, h2 = _calcular_horarios_12h(hora_padrao)
    base: dict[str, Any] = {
        "suportado_nativo": sistema == "Windows",
        "sistema": sistema,
        "nome_tarefa": NOME_TAREFA_WINDOWS,
        "ativo": False,
        "hora_inicial": h1,
        "horarios": [h1, h2],
        "proxima_execucao": None,
        "ultima_execucao": None,
        "comando": comando,
        "cron_exemplo": _cron_exemplo_12h(h1, config_path, status_path),
    }
    if sistema != "Windows":
        return base

    try:
        rc, saida, _ = _rodar_schtasks(
            ["/Query", "/TN", NOME_TAREFA_WINDOWS, "/FO", "LIST", "/V"],
            timeout=10,
        )
    except Exception as erro:
        base["erro"] = str(erro)
        return base

    if rc != 0:
        return base

    base["ativo"] = True

    # Extrai os horários de início de forma independente de idioma via /XML
    horarios_via_xml = False
    try:
        rc_xml, saida_xml, _ = _rodar_schtasks(
            ["/Query", "/TN", NOME_TAREFA_WINDOWS, "/XML"], timeout=10
        )
        if rc_xml == 0:
            matches_xml = re.findall(r"<StartBoundary>[^<]*T(\d{2}):(\d{2})", saida_xml)
            if matches_xml:
                h_ini, h_seg = _calcular_horarios_12h(
                    f"{matches_xml[0][0]}:{matches_xml[0][1]}"
                )
                base["hora_inicial"] = h_ini
                base["horarios"] = [h_ini, h_seg]
                horarios_via_xml = True
    except Exception:
        pass

    for linha in saida.splitlines():
        if ":" not in linha:
            continue
        chave, valor = linha.split(":", 1)
        chave_norm = chave.strip().lower()
        valor_limpo = valor.strip()
        if (
            not horarios_via_xml
            and any(k in chave_norm for k in ("hora de início", "hora de inicio", "start time"))
        ):
            m = re.search(r"(\d{1,2}):(\d{2})", valor_limpo)
            if m:
                hh = int(m.group(1))
                mm = int(m.group(2))
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    h_ini, h_seg = _calcular_horarios_12h(f"{hh:02d}:{mm:02d}")
                    base["hora_inicial"] = h_ini
                    base["horarios"] = [h_ini, h_seg]
                    horarios_via_xml = True
        elif any(k in chave_norm for k in ("próxima execução", "proxima execucao", "next run time")):
            if not base["proxima_execucao"] or base["proxima_execucao"].upper() == "N/A":
                if valor_limpo:
                    base["proxima_execucao"] = valor_limpo
        elif any(k in chave_norm for k in ("última execução", "ultima execucao", "last run time")):
            if not base["ultima_execucao"] or base["ultima_execucao"].upper() == "N/A":
                if valor_limpo:
                    base["ultima_execucao"] = valor_limpo

    return base


def configurar_agendamento_12h(
    config_path: Path, status_path: Path, hora_inicial: str
) -> dict[str, Any]:
    h1, h2 = _calcular_horarios_12h(hora_inicial)
    if platform.system() != "Windows":
        raise RuntimeError(
            "O agendamento automático via schtasks só está disponível no Windows. "
            "No Linux/macOS, use a linha de cron exibida no painel."
        )

    xml_conteudo = _gerar_xml_tarefa_12h(h1, config_path, status_path)
    tmp_xml: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".xml", delete=False
        ) as tmp:
            tmp.write(xml_conteudo.encode("utf-16"))
            tmp_xml = Path(tmp.name)

        rc, stdout, stderr = _rodar_schtasks(
            ["/Create", "/TN", NOME_TAREFA_WINDOWS, "/XML", str(tmp_xml), "/F"],
            timeout=15,
        )
    finally:
        if tmp_xml and tmp_xml.exists():
            try:
                tmp_xml.unlink()
            except OSError:
                pass

    if rc != 0:
        detalhe = (stderr or stdout or "Erro desconhecido").strip()
        raise RuntimeError(f"Falha ao criar tarefa no Windows: {detalhe}")

    info = consultar_agendamento(config_path, status_path, hora_padrao=h1)
    info["ativo"] = True
    info["hora_inicial"] = h1
    info["horarios"] = [h1, h2]
    return info


def remover_agendamento_12h(config_path: Path, status_path: Path) -> dict[str, Any]:
    if platform.system() != "Windows":
        raise RuntimeError("Remoção via schtasks disponível apenas no Windows.")

    rc, stdout, stderr = _rodar_schtasks(
        ["/Delete", "/TN", NOME_TAREFA_WINDOWS, "/F"], timeout=15
    )
    if rc != 0:
        detalhe = (stderr or stdout or "").strip()
        if (
            "não pôde encontrar" not in detalhe.lower()
            and "nao pode encontrar" not in detalhe.lower()
            and "cannot find" not in detalhe.lower()
        ):
            raise RuntimeError(f"Falha ao remover tarefa no Windows: {detalhe}")

    return consultar_agendamento(config_path, status_path)


class _LogStreamHandler(logging.Handler):
    def __init__(self, app: PainelApp) -> None:
        super().__init__()
        self._app = app
        self.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            linha = self.format(record)
            self._app.publicar_log(linha, record.levelname)
        except Exception:
            pass


class PainelApp:
    def __init__(
        self,
        config_path: Path = bot.DEFAULT_CONFIG_PATH,
        status_path: Path = bot.DEFAULT_STATUS_PATH,
        ui_dir: Path | None = None,
    ) -> None:
        self.config_path = config_path.resolve()
        self.status_path = status_path.resolve()
        self.ui_dir = (ui_dir or resolver_dir_ui()).resolve()

        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._executando = False
        self._ultima_execucao: str | None = None
        self._ultimo_codigo: int | None = None
        self._run_thread: threading.Thread | None = None
        self._server: ThreadingHTTPServer | None = None
        self.modo_janela: bool = False

        self._logs: deque[dict[str, str]] = deque(maxlen=400)
        self._subscribers: list[queue.Queue[tuple[str, dict[str, Any]]]] = []
        self._sub_lock = threading.Lock()

        self._carregar_logs_iniciais()

    def _carregar_logs_iniciais(self) -> None:
        log_hoje = bot.LOGS_DIR / f"bot_{datetime.now().strftime('%Y-%m-%d')}.log"
        if not log_hoje.exists():
            return
        try:
            linhas = log_hoje.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
            for linha in linhas:
                nivel = "ERROR" if "[ERROR]" in linha else ("WARNING" if "[WARNING]" in linha else "INFO")
                self._logs.append({"linha": linha, "nivel": nivel})
        except OSError:
            pass

    def publicar_log(self, linha: str, nivel: str = "INFO") -> None:
        evento = {"linha": linha, "nivel": nivel}
        self._logs.append(evento)
        self._broadcast("log", evento)

    def _broadcast(self, tipo: str, dados: dict[str, Any]) -> None:
        with self._sub_lock:
            vivos: list[queue.Queue[tuple[str, dict[str, Any]]]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait((tipo, dados))
                    vivos.append(q)
                except queue.Full:
                    vivos.append(q)
            self._subscribers = vivos

    def inscrever_sse(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=200)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def desinscrever_sse(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _ler_config_bruto(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return dict(bot.DEFAULT_CONFIG)
        with self.config_path.open("r", encoding="utf-8") as f:
            dados = json.load(f)
        if not isinstance(dados, dict):
            return dict(bot.DEFAULT_CONFIG)
        return {**bot.DEFAULT_CONFIG, **dados}

    def _ler_config_efetivo(self) -> dict[str, Any]:
        cfg = self._ler_config_bruto()
        if os.environ.get("AUREUM_SENHA"):
            cfg["senha_padrao"] = os.environ["AUREUM_SENHA"]
        if os.environ.get("AUREUM_WEBHOOK_DISCORD"):
            cfg["webhook_discord"] = os.environ["AUREUM_WEBHOOK_DISCORD"]
        return cfg

    def _materializar_contas_bruto(self, cfg_bruto: dict[str, Any]) -> list[dict[str, Any]]:
        """Converte prefixo_usuario + contas_extras em lista explícita mantendo senhas individuais."""
        itens: list[dict[str, Any]] = []
        vistas: set[str] = set()

        prefixo = str(cfg_bruto.get("prefixo_usuario", "")).strip()
        total_num = int(cfg_bruto.get("total_numericas", 0))
        if prefixo:
            for nome in [prefixo] + [f"{prefixo}{n}" for n in range(1, total_num + 1)]:
                if nome and nome not in vistas:
                    itens.append({"usuario": nome, "senha": ""})
                    vistas.add(nome)

        for item in cfg_bruto.get("contas_extras", []):
            if isinstance(item, str):
                nome = item.strip()
                senha_indiv = ""
            elif isinstance(item, dict):
                nome = str(item.get("usuario", "")).strip()
                senha_indiv = str(item.get("senha") or "")
            else:
                continue
            if nome and nome not in vistas:
                itens.append({"usuario": nome, "senha": senha_indiv})
                vistas.add(nome)

        return itens

    def _salvar_lista_contas(
        self, cfg_bruto: dict[str, Any], contas_lista: list[dict[str, Any]]
    ) -> None:
        extras: list[Any] = []
        for item in contas_lista:
            usuario = item["usuario"].strip()
            senha_indiv = item.get("senha", "")
            if senha_indiv:
                extras.append({"usuario": usuario, "senha": senha_indiv})
            else:
                extras.append(usuario)

        cfg_bruto["prefixo_usuario"] = ""
        cfg_bruto["total_numericas"] = 0
        cfg_bruto["contas_extras"] = extras

        usuarios_validos = {item["usuario"] for item in contas_lista}
        cfg_bruto["contas_pausadas"] = [
            u for u in cfg_bruto.get("contas_pausadas", []) if u in usuarios_validos
        ]
        bot.salvar_config_atomico(self.config_path, cfg_bruto)

    def obter_estado(self) -> dict[str, Any]:
        with self._lock:
            cfg_bruto = self._ler_config_bruto()
            cfg_efetivo = self._ler_config_efetivo()
            status = bot.carregar_status(self.status_path)
            agora = bot.obter_agora(cfg_efetivo)
            cooldown_h = float(cfg_efetivo["cooldown_votos_horas"])
            votos_esp = int(cfg_efetivo["votos_esperados"])

            pausadas = {
                str(u).strip()
                for u in cfg_bruto.get("contas_pausadas", [])
                if isinstance(u, str) and u.strip()
            }
            contas_raw = self._materializar_contas_bruto(cfg_bruto)
            senha_padrao_efetiva = str(cfg_efetivo.get("senha_padrao", ""))

            contas_view: list[dict[str, Any]] = []
            for item in contas_raw:
                usuario = item["usuario"]
                senha_indiv = item.get("senha", "")
                usa_padrao = not bool(senha_indiv)
                tem_senha = bool(senha_indiv or senha_padrao_efetiva)
                reg = status.get(usuario)
                roleta_feita = bot.roleta_concluida_hoje(reg, agora)
                restante_td = bot.tempo_restante_votos(reg, agora, cooldown_h, votos_esp)
                ult_dt = bot._parse_iso(reg.get("concluida_em")) if reg else None
                ult_txt = (
                    bot._normalizar_dt(ult_dt, agora).strftime("%d/%m %H:%M")
                    if ult_dt
                    else "-"
                )
                contas_view.append(
                    {
                        "usuario": usuario,
                        "pausada": usuario in pausadas,
                        "usa_senha_padrao": usa_padrao,
                        "tem_senha": tem_senha,
                        "roleta_feita": roleta_feita,
                        "votos_disponivel": restante_td is None,
                        "votos_texto": bot.formatar_timedelta(restante_td),
                        "ultima_conclusao": ult_txt,
                    }
                )

            config_segura = {k: cfg_efetivo[k] for k in CAMPOS_CONFIG_EDITAVEIS}
            config_segura["tem_senha_padrao"] = bool(senha_padrao_efetiva)
            config_segura["senha_por_env"] = bool(os.environ.get("AUREUM_SENHA"))
            config_segura["webhook_discord"] = (
                "(definido via AUREUM_WEBHOOK_DISCORD)"
                if os.environ.get("AUREUM_WEBHOOK_DISCORD")
                else str(cfg_bruto.get("webhook_discord", ""))
            )
            config_segura["webhook_por_env"] = bool(os.environ.get("AUREUM_WEBHOOK_DISCORD"))

            return {
                "config_existe": self.config_path.exists(),
                "config_path": str(self.config_path),
                "modo_janela": self.modo_janela,
                "agora": agora.strftime("%d/%m/%Y %H:%M:%S"),
                "contas": contas_view,
                "config": config_segura,
                "execucao": {
                    "executando": self._executando,
                    "ultima_execucao": self._ultima_execucao,
                    "ultimo_codigo": self._ultimo_codigo,
                },
            }

    def adicionar_contas(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg_bruto = self._ler_config_bruto()
            contas_lista = self._materializar_contas_bruto(cfg_bruto)
            existentes = {c["usuario"] for c in contas_lista}

            modo = str(payload.get("modo", "unica")).strip().lower()
            usar_padrao = bool(payload.get("usar_senha_padrao", True))
            senha_indiv = "" if usar_padrao else str(payload.get("senha", ""))
            if not usar_padrao and not senha_indiv.strip():
                raise ValueError("Informe a senha individual ou marque 'Usar senha padrão'.")

            adicionadas: list[str] = []
            ignoradas: list[str] = []

            if modo == "lote":
                prefixo = str(payload.get("prefixo", "")).strip()
                if not prefixo:
                    raise ValueError("Informe o prefixo das contas.")
                inicio = int(payload.get("inicio", 1))
                fim = int(payload.get("fim", 1))
                incluir_base = bool(payload.get("incluir_base", False))
                if inicio < 0 or fim < inicio or (fim - inicio) > 200:
                    raise ValueError("Intervalo inválido (máximo de 200 contas por lote).")

                nomes: list[str] = []
                if incluir_base:
                    nomes.append(prefixo)
                nomes.extend(f"{prefixo}{n}" for n in range(inicio, fim + 1))
            else:
                usuario = str(payload.get("usuario", "")).strip()
                if not usuario:
                    raise ValueError("Informe o nome de usuário da conta.")
                nomes = [usuario]

            for nome in nomes:
                if nome in existentes:
                    ignoradas.append(nome)
                else:
                    contas_lista.append({"usuario": nome, "senha": senha_indiv})
                    existentes.add(nome)
                    adicionadas.append(nome)

            if not adicionadas:
                raise ValueError("Nenhuma conta nova foi adicionada (já cadastrada).")

            self._salvar_lista_contas(cfg_bruto, contas_lista)
            self.publicar_log(
                f"Conta(s) adicionada(s): {', '.join(adicionadas)}", "INFO"
            )
            self._broadcast("state", {"motivo": "contas_atualizadas"})
            return {"adicionadas": adicionadas, "ignoradas": ignoradas}

    def atualizar_conta(self, usuario: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg_bruto = self._ler_config_bruto()
            contas_lista = self._materializar_contas_bruto(cfg_bruto)
            alvo = next((c for c in contas_lista if c["usuario"] == usuario), None)
            if alvo is None:
                raise KeyError(f"Conta não encontrada: {usuario}")

            if "usar_senha_padrao" in payload:
                if bool(payload["usar_senha_padrao"]):
                    alvo["senha"] = ""
                else:
                    nova_senha = str(payload.get("senha", ""))
                    if not nova_senha.strip():
                        raise ValueError("Informe a nova senha individual.")
                    alvo["senha"] = nova_senha
            elif "senha" in payload and str(payload["senha"]).strip():
                alvo["senha"] = str(payload["senha"])

            pausadas = list(cfg_bruto.get("contas_pausadas", []))
            if "pausada" in payload:
                if bool(payload["pausada"]):
                    if usuario not in pausadas:
                        pausadas.append(usuario)
                else:
                    pausadas = [u for u in pausadas if u != usuario]
                cfg_bruto["contas_pausadas"] = pausadas

            self._salvar_lista_contas(cfg_bruto, contas_lista)
            self.publicar_log(f"Conta atualizada: {usuario}", "INFO")
            self._broadcast("state", {"motivo": "conta_atualizada"})
            return {"usuario": usuario, "ok": True}

    def remover_conta(self, usuario: str) -> dict[str, Any]:
        with self._lock:
            cfg_bruto = self._ler_config_bruto()
            contas_lista = self._materializar_contas_bruto(cfg_bruto)
            nova_lista = [c for c in contas_lista if c["usuario"] != usuario]
            if len(nova_lista) == len(contas_lista):
                raise KeyError(f"Conta não encontrada: {usuario}")

            self._salvar_lista_contas(cfg_bruto, nova_lista)
            self.publicar_log(f"Conta removida: {usuario}", "INFO")
            self._broadcast("state", {"motivo": "conta_removida"})
            return {"usuario": usuario, "removida": True}

    def atualizar_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg_bruto = self._ler_config_bruto()

            if "url_base" in payload:
                cfg_bruto["url_base"] = str(payload["url_base"]).strip()
            if "cooldown_votos_horas" in payload:
                cfg_bruto["cooldown_votos_horas"] = float(payload["cooldown_votos_horas"])
            if "votos_esperados" in payload:
                cfg_bruto["votos_esperados"] = int(payload["votos_esperados"])
            if "max_tentativas" in payload:
                cfg_bruto["max_tentativas"] = max(1, int(payload["max_tentativas"]))
            if "paralelo" in payload:
                cfg_bruto["paralelo"] = max(1, int(payload["paralelo"]))
            if "headless" in payload:
                cfg_bruto["headless"] = bool(payload["headless"])
            if "otimizar_headless" in payload:
                cfg_bruto["otimizar_headless"] = bool(payload["otimizar_headless"])
            if "navegador" in payload:
                nav = str(payload["navegador"]).strip().lower()
                if nav not in ("auto", "msedge", "chrome", "chromium"):
                    raise ValueError(f"Navegador inválido: {nav}")
                cfg_bruto["navegador"] = nav
            if "timeout_ms" in payload:
                cfg_bruto["timeout_ms"] = int(payload["timeout_ms"])
            if "timeout_confirmacao_voto_s" in payload:
                cfg_bruto["timeout_confirmacao_voto_s"] = float(
                    payload["timeout_confirmacao_voto_s"]
                )
            if "espera_confirmacao_voto_s" in payload:
                cfg_bruto["espera_confirmacao_voto_s"] = float(
                    payload["espera_confirmacao_voto_s"]
                )
            if "espera_max_cooldown_curto_s" in payload:
                cfg_bruto["espera_max_cooldown_curto_s"] = float(
                    payload["espera_max_cooldown_curto_s"]
                )
            if "intervalo_entre_contas_s" in payload:
                cfg_bruto["intervalo_entre_contas_s"] = float(
                    payload["intervalo_entre_contas_s"]
                )
            if "espera_rate_limit_s" in payload:
                cfg_bruto["espera_rate_limit_s"] = float(payload["espera_rate_limit_s"])
            if "timezone" in payload:
                cfg_bruto["timezone"] = str(payload["timezone"]).strip()
            if "retencao_dias" in payload:
                cfg_bruto["retencao_dias"] = int(payload["retencao_dias"])
            if "notificar_apenas_erros" in payload:
                cfg_bruto["notificar_apenas_erros"] = bool(payload["notificar_apenas_erros"])
            if "webhook_discord" in payload and not os.environ.get("AUREUM_WEBHOOK_DISCORD"):
                cfg_bruto["webhook_discord"] = str(payload["webhook_discord"]).strip()
            if "senha_padrao" in payload and str(payload["senha_padrao"]).strip():
                cfg_bruto["senha_padrao"] = str(payload["senha_padrao"])

            contas_ativas = bot.montar_contas(cfg_bruto, incluir_pausadas=False)
            bot.validar_config(cfg_bruto, contas_ativas, validar_credenciais=False)
            bot.salvar_config_atomico(self.config_path, cfg_bruto)
            self.publicar_log("Configurações salvas com sucesso.", "INFO")
            self._broadcast("state", {"motivo": "config_atualizada"})
            return {"ok": True}

    def listar_screenshots(self) -> list[dict[str, Any]]:
        if not bot.SCREENSHOTS_DIR.exists():
            return []
        arquivos = sorted(
            (p for p in bot.SCREENSHOTS_DIR.glob("*.png") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:40]
        saida: list[dict[str, Any]] = []
        for p in arquivos:
            st = p.stat()
            saida.append(
                {
                    "nome": p.name,
                    "tamanho_kb": round(st.st_size / 1024, 1),
                    "modificado_em": datetime.fromtimestamp(st.st_mtime).strftime("%d/%m/%Y %H:%M:%S"),
                }
            )
        return saida

    def iniciar_execucao(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._run_lock:
            if self._executando:
                raise RuntimeError("Já existe uma execução em andamento.")

            cfg = self._ler_config_efetivo()
            contas_todas = bot.montar_contas(cfg, incluir_pausadas=False)
            selecionadas = payload.get("contas")
            if isinstance(selecionadas, list) and selecionadas:
                alvo_set = {str(u).strip() for u in selecionadas}
                contas = [c for c in contas_todas if c.usuario in alvo_set]
            else:
                contas = contas_todas

            if not contas:
                raise ValueError("Nenhuma conta ativa selecionada para execução.")

            bot.validar_config(cfg, contas, validar_credenciais=True)

            modo = str(payload.get("modo", "tudo")).strip().lower()
            forcar = bool(payload.get("forcar", False))
            headless = (
                bool(payload["headless"])
                if "headless" in payload and payload["headless"] is not None
                else bool(cfg.get("headless", False))
            )

            args = argparse.Namespace(
                headless=headless,
                visivel=not headless,
                so_roleta=(modo == "roleta"),
                so_votos=(modo == "votos"),
                conta=[c.usuario for c in contas],
                forcar=forcar,
                paralelo=None,
                tentativas=None,
                navegador=None,
                status=False,
                config=str(self.config_path),
                status_file=str(self.status_path),
                loop=False,
                intervalo_min=None,
                sem_pausa=True,
            )

            self._executando = True
            self._broadcast("state", {"motivo": "execucao_iniciada"})

            def _worker() -> None:
                logger = bot.configurar_logger()
                stream_handler = _LogStreamHandler(self)
                logger.addHandler(stream_handler)
                codigo = 1
                try:
                    status = bot.carregar_status(self.status_path)
                    codigo = asyncio.run(
                        bot.executar_ciclo(
                            contas=contas,
                            status=status,
                            status_path=self.status_path,
                            config=cfg,
                            args=args,
                            headless=headless,
                            navegador=str(cfg.get("navegador", "auto")),
                            paralelo=max(1, int(cfg.get("paralelo", 1))),
                            max_tentativas=max(1, int(cfg.get("max_tentativas", 2))),
                            logger=logger,
                        )
                    )
                except Exception as erro:
                    logger.error("Erro crítico na execução: %s", erro)
                    codigo = 1
                finally:
                    logger.removeHandler(stream_handler)
                    with self._run_lock:
                        self._executando = False
                        self._ultimo_codigo = codigo
                        self._ultima_execucao = bot.obter_agora(cfg).strftime("%d/%m/%Y %H:%M:%S")
                    self._broadcast("state", {"motivo": "execucao_finalizada"})

            self._run_thread = threading.Thread(target=_worker, daemon=True)
            self._run_thread.start()
            return {"iniciado": True, "total_contas": len(contas)}


def _criar_handler(app: PainelApp) -> type[BaseHTTPRequestHandler]:
    class AureumHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _enviar_json(self, dados: Any, status: int = HTTPStatus.OK) -> None:
            corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def _ler_json(self) -> dict[str, Any]:
            tamanho = int(self.headers.get("Content-Length", "0") or "0")
            if tamanho <= 0:
                return {}
            bruto = self.rfile.read(tamanho)
            dados = json.loads(bruto.decode("utf-8"))
            if not isinstance(dados, dict):
                raise ValueError("Corpo JSON inválido.")
            return dados

        def _servir_arquivo(self, caminho: Path) -> None:
            if not caminho.exists() or not caminho.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(caminho))
            content_type = mime or "application/octet-stream"
            if content_type.startswith("text/") or content_type == "application/javascript":
                content_type += "; charset=utf-8"
            corpo = caminho.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def _servir_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = app.inscrever_sse()
            try:
                while True:
                    try:
                        tipo, dados = q.get(timeout=15)
                        msg = f"event: {tipo}\ndata: {json.dumps(dados, ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        msg = ": keepalive\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.desinscrever_sse(q)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            rota = parsed.path

            if rota == "/api/state":
                self._enviar_json(app.obter_estado())
                return
            if rota == "/api/schedule":
                self._enviar_json(consultar_agendamento(app.config_path, app.status_path))
                return
            if rota == "/api/logs":
                self._enviar_json({"logs": list(app._logs)})
                return
            if rota == "/api/logs/stream":
                self._servir_sse()
                return
            if rota == "/api/screenshots":
                self._enviar_json({"screenshots": app.listar_screenshots()})
                return
            if rota.startswith("/api/screenshots/"):
                nome = urllib.parse.unquote(rota[len("/api/screenshots/") :])
                if Path(nome).name != nome or not nome.lower().endswith(".png"):
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                self._servir_arquivo(bot.SCREENSHOTS_DIR / nome)
                return

            if rota in ("/", "/index.html"):
                self._servir_arquivo(app.ui_dir / "index.html")
                return

            rel = rota.lstrip("/")
            alvo = (app.ui_dir / rel).resolve()
            if app.ui_dir in alvo.parents and alvo.is_file():
                self._servir_arquivo(alvo)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            rota = parsed.path
            try:
                payload = self._ler_json()
                if rota == "/api/accounts":
                    res = app.adicionar_contas(payload)
                    self._enviar_json(res, HTTPStatus.CREATED)
                elif rota == "/api/schedule":
                    hora = str(payload.get("hora_inicial", "08:00"))
                    res = configurar_agendamento_12h(app.config_path, app.status_path, hora)
                    app.publicar_log(
                        f"Agendamento 12h ativado ({' e '.join(res['horarios'])}).", "INFO"
                    )
                    self._enviar_json(res)
                elif rota == "/api/run":
                    res = app.iniciar_execucao(payload)
                    self._enviar_json(res, HTTPStatus.ACCEPTED)
                elif rota == "/api/shutdown":
                    self._enviar_json({"ok": True})
                    if app._server:
                        threading.Thread(target=app._server.shutdown, daemon=True).start()
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except (ValueError, KeyError) as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.BAD_REQUEST)
            except RuntimeError as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.CONFLICT)
            except Exception as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            rota = parsed.path
            try:
                payload = self._ler_json()
                if rota == "/api/settings":
                    self._enviar_json(app.atualizar_config(payload))
                elif rota.startswith("/api/accounts/"):
                    usuario = urllib.parse.unquote(rota[len("/api/accounts/") :])
                    self._enviar_json(app.atualizar_conta(usuario, payload))
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except KeyError as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.NOT_FOUND)
            except ValueError as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.BAD_REQUEST)
            except Exception as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            rota = parsed.path
            try:
                if rota.startswith("/api/accounts/"):
                    usuario = urllib.parse.unquote(rota[len("/api/accounts/") :])
                    self._enviar_json(app.remover_conta(usuario))
                elif rota == "/api/schedule":
                    res = remover_agendamento_12h(app.config_path, app.status_path)
                    app.publicar_log("Agendamento 12h removido.", "INFO")
                    self._enviar_json(res)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except KeyError as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.NOT_FOUND)
            except RuntimeError as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.BAD_REQUEST)
            except Exception as erro:
                self._enviar_json({"erro": str(erro)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return AureumHandler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Servidor HTTP que ignora desconexões normais do navegador (ex.: WinError 10053/10054)."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc_value, _ = sys.exc_info()
        if isinstance(
            exc_value, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)
        ):
            return
        if isinstance(exc_value, OSError) and getattr(exc_value, "winerror", None) in (
            10053,
            10054,
        ):
            return
        super().handle_error(request, client_address)


def criar_servidor(
    app: PainelApp, host: str = "127.0.0.1", porta: int = 8765
) -> ThreadingHTTPServer:
    handler = _criar_handler(app)
    try:
        server = _QuietThreadingHTTPServer((host, porta), handler)
    except OSError:
        server = _QuietThreadingHTTPServer((host, 0), handler)
    server.daemon_threads = True
    app._server = server
    return server


def _tentar_janela_nativa(url: str, app: PainelApp, server: ThreadingHTTPServer) -> bool:
    try:
        import webview  # type: ignore[import-not-found]
    except Exception:
        return False

    app.modo_janela = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        webview.create_window(
            "AureumVoter",
            url,
            width=1020,
            height=720,
            min_size=(780, 520),
            background_color="#0b0906",
        )
        webview.start()
        return True
    except Exception:
        app.modo_janela = False
        return False
    finally:
        server.shutdown()
        server.server_close()


def iniciar_painel(
    config_path: Path = bot.DEFAULT_CONFIG_PATH,
    status_path: Path = bot.DEFAULT_STATUS_PATH,
    porta: int = 8765,
    abrir_navegador: bool = True,
    usar_janela_nativa: bool = True,
) -> None:
    app = PainelApp(config_path=config_path, status_path=status_path)
    server = criar_servidor(app, host="127.0.0.1", porta=porta)
    porta_real = server.server_address[1]
    url = f"http://127.0.0.1:{porta_real}"
    app.publicar_log(f"AureumVoter pronto ({url}).", "INFO")

    if abrir_navegador and usar_janela_nativa and platform.system() == "Windows":
        if _tentar_janela_nativa(url, app, server):
            return
        # Caso pywebview falhe depois de encerrar o servidor, recria para o fallback no navegador
        server = criar_servidor(app, host="127.0.0.1", porta=porta)
        porta_real = server.server_address[1]
        url = f"http://127.0.0.1:{porta_real}"

    if sys.stdout is not None:
        print(f"AureumVoter — Painel local ativo em: {url}")
        print("Feche pelo botão 'Encerrar' na página ou pressione Ctrl+C.")

    if abrir_navegador:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if sys.stdout is not None:
            print("\nPainel encerrado.")
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Painel Web Local do AureumVoter.")
    parser.add_argument("--config", type=str, help="Caminho para config.json.")
    parser.add_argument("--status-file", type=str, help="Caminho para status_contas.json.")
    parser.add_argument("--porta", type=int, default=8765, help="Porta local (padrão: 8765).")
    parser.add_argument("--no-browser", action="store_true", help="Não abre o navegador.")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Força abertura no navegador em vez de janela nativa.",
    )
    args = parser.parse_args()

    iniciar_painel(
        config_path=Path(args.config).resolve() if args.config else bot.DEFAULT_CONFIG_PATH,
        status_path=Path(args.status_file).resolve() if args.status_file else bot.DEFAULT_STATUS_PATH,
        porta=args.porta,
        abrir_navegador=not args.no_browser,
        usar_janela_nativa=not args.browser,
    )


if __name__ == "__main__":
    main()
